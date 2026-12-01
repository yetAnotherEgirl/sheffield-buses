import 'dart:async';

import 'package:flutter/widgets.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'data/models.dart';
import 'data/timetable_db.dart';
import 'data/timetable_remap.dart';
import 'data/timetable_sync.dart';
import 'live/bods_client.dart';

enum TimetableState { loading, ready, missing }

/// App-wide state: the timetable database, the user's API key and favourites.
///
/// A newer timetable can be swapped in while the app is running. Ids in the
/// database (stops, routes, patterns, trips) are renumbered by every build,
/// so anything holding a [Stop], [RouteInfo] or other database-derived object
/// must re-resolve it after a swap: stops by ATCO code with [resolveStop],
/// routes with [resolveRoute] given the [generation] they came from.
class AppState extends ChangeNotifier {
  AppState({
    TimetableSync? sync,
    DateTime Function()? clock,
    Future<TimetableDb> Function(String path)? openDb,
    this.retireAfter = const Duration(minutes: 1),
  })  : _sync = sync ?? TimetableSync(),
        _clock = clock ?? DateTime.now,
        _openDb = openDb ?? TimetableDb.open;

  final TimetableSync _sync;
  final DateTime Function() _clock;
  final Future<TimetableDb> Function(String path) _openDb;
  static const _secure = FlutterSecureStorage();
  static const _keyName = 'bods_api_key';
  static const _favName = 'favourite_stops';
  static const _filterName = 'operator_filter';

  TimetableState timetableState = TimetableState.loading;
  String? timetableError;
  bool updating = false;
  TimetableDb? db;
  String? timetableVersion;
  List<Stop> stops = const [];

  /// Goes up by one each time a timetable is opened. Objects read from the
  /// database belong to the generation that was current when they were read.
  int generation = 0;

  /// After a swap the previous database stays open this long, so queries
  /// and screens still holding it can finish; then it is closed (after any
  /// query still running).
  final Duration retireAfter;

  Map<String, Stop> _stopsByAtco = const {};

  /// Route ids of generation g -> route ids of generation g + 1.
  final Map<int, Map<int, int>> _routeRemaps = {};
  final Map<TimetableDb, Timer> _retiring = {};
  Future<void> _openQueue = Future.value();

  String? apiKey;
  BodsClient? bods;
  Set<String> favourites = {};

  /// Operator codes the user has hidden.
  Set<String> hiddenOperators = {};

  late SharedPreferences _prefs;

  /// Android keeps the app alive in the background for days, so a new
  /// timetable is also looked for when the app comes back to the foreground.
  /// The check downloads only the small signed manifest unless it has changed.
  static const recheckAfter = Duration(hours: 3);

  /// After a failed check (often just no signal), the next one is allowed
  /// after this, doubling with each failure in a row up to [recheckAfter].
  static const retryAfterFailure = Duration(minutes: 2);

  /// When the next check on resume is due; null: as soon as possible.
  DateTime? _nextCheck;
  int _failures = 0;
  AppLifecycleListener? _lifecycle;

  /// While the app stays in the foreground after a failed check, the check
  /// is retried when the backoff runs out (there may be no resume to do it).
  Timer? _retryTimer;
  bool _foreground = true;

  /// How long to wait after [failures] failed checks in a row.
  static Duration retryDelay(int failures) {
    if (failures <= 0) return recheckAfter;
    final d = retryAfterFailure * (1 << (failures - 1).clamp(0, 20));
    return d < recheckAfter ? d : recheckAfter;
  }

  Future<void> init() async {
    _prefs = await SharedPreferences.getInstance();
    favourites = (_prefs.getStringList(_favName) ?? const []).toSet();
    hiddenOperators = (_prefs.getStringList(_filterName) ?? const []).toSet();
    apiKey = await _secure.read(key: _keyName);
    _rebuildBods();

    var path = await _sync.installedPath();
    if (path != null) {
      try {
        await _open(path);
      } catch (e) {
        // A damaged file would otherwise be kept for good: the manifest
        // still matches, so update() would never download it again.
        debugPrint('installed timetable unusable, downloading it again: $e');
        await _discardInstalled();
        path = null;
      }
    }
    if (path != null) {
      _listenForResume();
      updateTimetable(background: true);
    } else {
      // Resumes are only listened for once this first download has finished
      // (or failed); while it runs there is nothing more to check.
      try {
        await updateTimetable();
      } finally {
        _listenForResume();
      }
    }
  }

  void _listenForResume() => _lifecycle ??= AppLifecycleListener(onResume: onResume, onHide: onHide);

  Future<void> _discardInstalled() async {
    try {
      await _sync.discardInstalled();
    } catch (e) {
      debugPrint('could not delete the installed timetable: $e');
    }
  }

  /// Opens the timetable at [path] and makes it current. Opens run one at a
  /// time, so two overlapping calls can't both take the same "old" database
  /// and leak one of them.
  Future<void> _open(String path) {
    final run = _openQueue.then((_) => _openNow(path));
    _openQueue = run.then((_) {}, onError: (_) {});
    return run;
  }

  Future<void> _openNow(String path) async {
    final old = db;
    final next = await _openDb(path);
    final List<Stop> nextStops;
    final Map<String, Stop> byAtco;
    final String? version;
    Map<int, int>? remap;
    try {
      await next.verify();
      nextStops = await next.areaStops();
      byAtco = await next.stopsByAtco();
      version = await next.meta('built_for');
      if (old != null) remap = matchRoutes(await old.routeKeys(), await next.routeKeys());
    } catch (_) {
      await next.close();
      rethrow;
    }
    if (remap != null) _routeRemaps[generation] = remap;
    generation++;
    stops = nextStops;
    _stopsByAtco = byAtco;
    timetableVersion = version;
    db = next;
    timetableState = TimetableState.ready;
    notifyListeners();
    if (old != null) _retire(old);
  }

  void _retire(TimetableDb old) {
    _retiring[old] = Timer(retireAfter, () {
      _retiring.remove(old);
      old.close();
    });
  }

  /// [s] as it is in the current timetable (matched by ATCO code), or null
  /// if the stop is no longer in it.
  Stop? resolveStop(Stop s) => _stopsByAtco[s.atco];

  /// The id in the current timetable of route [id] read in generation
  /// [from], or null if that route is no longer in it.
  int? resolveRouteId(int id, {required int from}) {
    var current = id;
    for (var g = from; g < generation; g++) {
      final next = _routeRemaps[g]?[current];
      if (next == null) return null;
      current = next;
    }
    return current;
  }

  /// [route], read in generation [from], as it is in the current timetable.
  RouteInfo? resolveRoute(RouteInfo route, {required int from}) {
    if (from == generation) return route;
    final id = resolveRouteId(route.id, from: from);
    return id == null ? null : RouteInfo(id: id, shortName: route.shortName, noc: route.noc);
  }

  /// Called when the app goes to the background: no retries from there.
  void onHide() {
    _foreground = false;
    _retryTimer?.cancel();
    _retryTimer = null;
  }

  /// Called when the app returns to the foreground.
  void onResume({DateTime? now}) {
    _foreground = true;
    final due = _nextCheck;
    if (due == null || !(now ?? _clock()).isBefore(due)) {
      updateTimetable(background: true); // the open timetable stays usable meanwhile
    }
  }

  /// Downloads a newer timetable if there is one. A [background] check was
  /// not asked for by the user: if it fails while a timetable is open it is
  /// only logged, and retried on a later resume.
  Future<void> updateTimetable({bool background = false}) async {
    if (updating) return;
    updating = true;
    if (!background) timetableError = null;
    notifyListeners();
    try {
      final path = await _sync.update();
      if (path != null) {
        try {
          await _open(path);
        } catch (_) {
          await _discardInstalled(); // so the next check downloads it again
          rethrow;
        }
      }
      _retryTimer?.cancel();
      _retryTimer = null;
      _failures = 0;
      _nextCheck = _clock().add(recheckAfter);
      timetableError = null;
      if (db == null) {
        // "Up to date", yet nothing could be opened (the damaged file could
        // not be deleted, say). Delete it again so the retry button
        // downloads, and show the retry screen rather than hang on loading.
        await _discardInstalled();
        timetableError = 'The saved timetable could not be opened. Try again to download it.';
        timetableState = TimetableState.missing;
      }
    } catch (e) {
      _failures++;
      final delay = retryDelay(_failures);
      _nextCheck = _clock().add(delay);
      _retryTimer?.cancel();
      _retryTimer = _foreground
          ? Timer(delay, () {
              _retryTimer = null;
              updateTimetable(background: true);
            })
          : null;
      if (background && db != null) {
        debugPrint('background timetable check failed: $e');
      } else {
        timetableError = e.toString();
      }
      if (db == null) timetableState = TimetableState.missing;
    } finally {
      updating = false;
      notifyListeners();
    }
  }

  Future<void> setApiKey(String? key) async {
    final k = key?.trim();
    if (k == null || k.isEmpty) {
      await _secure.delete(key: _keyName);
      apiKey = null;
    } else {
      await _secure.write(key: _keyName, value: k);
      apiKey = k;
    }
    _rebuildBods();
    notifyListeners();
  }

  void _rebuildBods() => bods = apiKey == null ? null : BodsClient(apiKey!);

  bool isFavourite(Stop s) => favourites.contains(s.atco);

  Future<void> toggleFavourite(Stop s) async {
    favourites = {...favourites};
    if (!favourites.remove(s.atco)) favourites.add(s.atco);
    await _prefs.setStringList(_favName, favourites.toList());
    notifyListeners();
  }

  List<Stop> get favouriteStops => stops.where(isFavourite).toList();

  Future<void> toggleOperator(String noc) async {
    hiddenOperators = {...hiddenOperators};
    if (!hiddenOperators.remove(noc)) hiddenOperators.add(noc);
    await _prefs.setStringList(_filterName, hiddenOperators.toList());
    notifyListeners();
  }

  @override
  void dispose() {
    _lifecycle?.dispose();
    _retryTimer?.cancel();
    for (final MapEntry(key: old, value: timer) in _retiring.entries) {
      timer.cancel();
      old.close();
    }
    _retiring.clear();
    super.dispose();
  }
}
