import 'package:flutter/widgets.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'data/models.dart';
import 'data/timetable_db.dart';
import 'data/timetable_sync.dart';
import 'live/bods_client.dart';

enum TimetableState { loading, ready, missing }

/// App-wide state: the timetable database, the user's API key and favourites.
class AppState extends ChangeNotifier {
  AppState({TimetableSync? sync}) : _sync = sync ?? TimetableSync();

  final TimetableSync _sync;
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
  DateTime? _lastCheck;
  AppLifecycleListener? _lifecycle;

  Future<void> init() async {
    _lifecycle = AppLifecycleListener(onResume: onResume);
    _prefs = await SharedPreferences.getInstance();
    favourites = (_prefs.getStringList(_favName) ?? const []).toSet();
    hiddenOperators = (_prefs.getStringList(_filterName) ?? const []).toSet();
    apiKey = await _secure.read(key: _keyName);
    _rebuildBods();

    final path = await _sync.installedPath();
    if (path != null) {
      await _open(path);
      updateTimetable(); // in the background
    } else {
      await updateTimetable();
    }
  }

  Future<void> _open(String path) async {
    final old = db;
    final next = await TimetableDb.open(path);
    stops = await next.areaStops();
    timetableVersion = await next.meta('built_for');
    db = next;
    timetableState = TimetableState.ready;
    notifyListeners();
    await old?.close();
  }

  /// Called when the app returns to the foreground.
  void onResume({DateTime? now}) {
    final last = _lastCheck;
    if (last == null || (now ?? DateTime.now()).difference(last) >= recheckAfter) {
      updateTimetable(); // in the background; the open timetable stays usable meanwhile
    }
  }

  /// Downloads a newer timetable if there is one.
  Future<void> updateTimetable() async {
    if (updating) return;
    updating = true;
    _lastCheck = DateTime.now();
    timetableError = null;
    notifyListeners();
    try {
      final path = await _sync.update();
      if (path != null) await _open(path);
    } catch (e) {
      timetableError = e.toString();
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
    super.dispose();
  }
}
