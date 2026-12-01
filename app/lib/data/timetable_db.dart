import 'dart:async';
import 'dart:typed_data';

import 'package:latlong2/latlong.dart';
import 'package:sqflite/sqflite.dart';

import 'geo.dart';
import 'models.dart';

/// Thrown by queries made after [TimetableDb.close] was called.
class TimetableClosedException implements Exception {
  @override
  String toString() => 'The timetable database has been replaced and closed';
}

/// A route identified the way it can be recognised in another build of the
/// database: ids are reassigned on every build, so use the operator, the
/// route number and the stops it serves.
typedef RouteKey = ({int id, String noc, String shortName, Set<String> atcos});

/// Read-only access to the timetable database built by pipeline/build_db.py.
///
/// Ids (stops, routes, patterns, trips) are only meaningful within one
/// database file; a newer build numbers everything afresh.
class TimetableDb {
  TimetableDb(this._raw);

  final Database _raw;
  final Map<int, TripGeometry> _geomCache = {};
  final Map<int, List<LatLng>> _shapeCache = {};

  int _active = 0;
  bool _closing = false;
  Completer<void>? _closed;

  static Future<TimetableDb> open(String path) async =>
      TimetableDb(await openDatabase(path, readOnly: true, singleInstance: false));

  /// True once [close] has been called; new queries then fail with
  /// [TimetableClosedException].
  bool get isClosed => _closing;

  /// Closes the database once the queries already running have finished.
  /// Queries started after this fail with [TimetableClosedException].
  Future<void> close() {
    _closing = true;
    final done = _closed ??= Completer<void>();
    if (_active == 0) _finishClose();
    return done.future;
  }

  void _finishClose() {
    final done = _closed!;
    if (done.isCompleted) return;
    _raw.close().then(done.complete, onError: done.completeError);
  }

  /// Runs [body] as one counted use of the connection, so [close] waits for it.
  Future<T> _use<T>(Future<T> Function(Database db) body) async {
    if (_closing) throw TimetableClosedException();
    _active++;
    try {
      return await body(_raw);
    } finally {
      _active--;
      if (_closing && _active == 0) _finishClose();
    }
  }

  /// Throws unless this looks like a whole, readable timetable: SQLite's
  /// quick integrity check (tens of milliseconds for this database) and the
  /// schema marker the pipeline writes.
  Future<void> verify() => _use((db) async {
        final check = await db.rawQuery('PRAGMA quick_check');
        final result = check.isEmpty ? null : check.first.values.first;
        if (result != 'ok') throw FormatException('timetable database is damaged: $result');
        final schema = await db.query('meta', where: 'key = ?', whereArgs: ['schema']);
        if (schema.isEmpty) throw const FormatException('timetable database has no schema version');
      });

  Future<String?> meta(String key) => _use((db) async {
        final rows = await db.query('meta', where: 'key = ?', whereArgs: [key]);
        return rows.isEmpty ? null : rows.first['value'] as String;
      });

  /// Stops inside the app's area (the ones drawn on the map).
  Future<List<Stop>> areaStops() => _use((db) async {
        final rows = await db.query('stops', where: 'in_area = 1');
        return rows.map(Stop.fromRow).toList();
      });

  /// Every stop, in the area or not, by ATCO code (stable across builds).
  Future<Map<String, Stop>> stopsByAtco() => _use((db) async {
        final rows = await db.query('stops');
        return {for (final r in rows) r['atco'] as String: Stop.fromRow(r)};
      });

  /// Every route with the stable facts needed to find it in another build.
  Future<List<RouteKey>> routeKeys() => _use((db) async {
        final rows = await db.rawQuery('''
          SELECT r.id, r.short_name, a.noc, s.atco FROM routes r
          JOIN agencies a ON a.id = r.agency_id
          LEFT JOIN route_stops rs ON rs.route_id = r.id
          LEFT JOIN stops s ON s.id = rs.stop_id''');
        final byId = <int, RouteKey>{};
        for (final r in rows) {
          final key = byId.putIfAbsent(
              r['id'] as int,
              () => (
                    id: r['id'] as int,
                    noc: r['noc'] as String,
                    shortName: r['short_name'] as String,
                    atcos: <String>{},
                  ));
          if (r['atco'] case final String atco) key.atcos.add(atco);
        }
        return byId.values.toList();
      });

  Future<Stop?> stopByAtco(String atco) => _use((db) async {
        final rows = await db.query('stops', where: 'atco = ?', whereArgs: [atco]);
        return rows.isEmpty ? null : Stop.fromRow(rows.first);
      });

  Future<List<Stop>> searchStops(String text, {int limit = 40}) => _use((db) async {
        final q = '%${text.trim().replaceAll('%', '').replaceAll('_', '')}%';
        final rows = await db.query('stops',
            where: 'in_area = 1 AND (name LIKE ? OR locality LIKE ? OR indicator LIKE ?)',
            whereArgs: [q, q, q],
            orderBy: 'name, indicator',
            limit: limit);
        return rows.map(Stop.fromRow).toList();
      });

  /// Routes whose number starts with [text] ("5" finds 5, 52, 52A...), exact
  /// matches first. Only routes that serve the app's area.
  Future<List<RouteSummary>> searchRoutes(String text, {int limit = 12}) => _use((db) async {
        final q = text.trim().replaceAll(RegExp(r'[%_\s]'), '').toUpperCase();
        if (q.isEmpty) return const [];
        final rows = await db.rawQuery('''
          SELECT r.id, r.short_name, a.noc FROM routes r JOIN agencies a ON a.id = r.agency_id
          WHERE upper(r.short_name) LIKE ? AND EXISTS (
            SELECT 1 FROM route_stops rs JOIN stops s ON s.id = rs.stop_id
            WHERE rs.route_id = r.id AND s.in_area = 1)''', ['$q%']);
        final routes = rows
            .map((r) => RouteInfo(
                id: r['id'] as int, shortName: r['short_name'] as String, noc: r['noc'] as String))
            .toList()
          ..sort((a, b) {
            final ea = a.shortName.toUpperCase() == q, eb = b.shortName.toUpperCase() == q;
            if (ea != eb) return ea ? -1 : 1;
            return compareRouteNames(a.shortName, b.shortName);
          });
        final out = <RouteSummary>[];
        for (final r in routes.take(limit)) {
          final heads = await db.rawQuery('''
            SELECT t.headsign, count(*) AS n FROM trips t JOIN patterns p ON p.id = t.pattern_id
            WHERE p.route_id = ? AND t.headsign != '' GROUP BY t.headsign ORDER BY n DESC LIMIT 2''', [r.id]);
          out.add(RouteSummary(r, heads.map((h) => h['headsign'] as String).toList()));
        }
        return out;
      });

  /// The main variant of [route] in each direction: the stop sequence and
  /// shape used by the most trips.
  Future<List<RouteVariant>> routeVariants(RouteInfo route) => _use((db) async {
        final patterns = await db.rawQuery('''
          SELECT p.id, p.direction, p.shape_id, count(t.id) AS n FROM patterns p
          JOIN trips t ON t.pattern_id = p.id
          WHERE p.route_id = ? GROUP BY p.id ORDER BY n DESC''', [route.id]);
        final seenDirections = <Object?>{};
        final out = <RouteVariant>[];
        for (final p in patterns) {
          if (!seenDirections.add(p['direction'])) continue;
          final pid = p['id'] as int;
          final stops = await db.rawQuery('''
            SELECT s.* FROM pattern_stops ps JOIN stops s ON s.id = ps.stop_id
            WHERE ps.pattern_id = ? ORDER BY ps.idx''', [pid]);
          final head = await db.rawQuery('''
            SELECT headsign, count(*) AS n FROM trips WHERE pattern_id = ?
            GROUP BY headsign ORDER BY n DESC LIMIT 1''', [pid]);
          final shapeId = p['shape_id'] as int?;
          final stopList = stops.map(Stop.fromRow).toList();
          out.add(RouteVariant(
            route: route,
            direction: p['direction'] as int?,
            headsign: head.isEmpty || (head.first['headsign'] as String).isEmpty
                ? stopList.last.name
                : head.first['headsign'] as String,
            stops: stopList,
            shape: shapeId == null
                ? stopList.map((s) => s.point).toList()
                : (_shapeCache[shapeId] ??= await _loadShape(db, shapeId)),
          ));
        }
        return out;
      });

  Future<List<RouteInfo>> routesForStop(int stopId) => _use((db) async {
        final rows = await db.rawQuery('''
          SELECT r.id, r.short_name, a.noc FROM route_stops rs
          JOIN routes r ON r.id = rs.route_id JOIN agencies a ON a.id = r.agency_id
          WHERE rs.stop_id = ?''', [stopId]);
        final routes = rows
            .map((r) => RouteInfo(
                id: r['id'] as int, shortName: r['short_name'] as String, noc: r['noc'] as String))
            .toList();
        routes.sort((a, b) => compareRouteNames(a.shortName, b.shortName));
        return routes;
      });

  /// Scheduled departures from [stopId] between [from] and [from] + [window].
  /// Includes trips that belong to yesterday's service but run after midnight.
  Future<List<Departure>> departures(int stopId, DateTime from, Duration window) => _use((db) async {
        final out = <Departure>[];
        final today = DateTime(from.year, from.month, from.day);
        for (final day in [today.subtract(const Duration(days: 1)), today]) {
          final serviceDay = DateTime(day.year, day.month, day.day);
          final start = secondsSince(serviceDay, from);
          final end = start + window.inSeconds;
          if (end < 0) continue;
          // ?1 stop, ?2 date, ?3 weekday bit (Monday = 0), ?4..?5 time window
          final rows = await db.rawQuery(
              _departuresSql, [stopId, yyyymmdd(serviceDay), serviceDay.weekday - 1, start, end]);
          out.addAll(rows.map((r) => _departure(r, serviceDay)));
        }
        out.sort((a, b) => a.scheduled.compareTo(b.scheduled));
        return out;
      });

  static Departure _departure(Map<String, Object?> r, DateTime serviceDay) => Departure(
        tripId: r['trip_id'] as int,
        route: RouteInfo(id: r['route_id'] as int, shortName: r['short_name'] as String, noc: r['noc'] as String),
        headsign: r['headsign'] as String,
        scheduled: atServiceTime(serviceDay, r['dep'] as int),
        serviceDay: serviceDay,
        stopIndex: r['idx'] as int,
        patternId: r['pattern_id'] as int,
        direction: r['direction'] as int?,
        tripStart: atServiceTime(serviceDay, r['start_time'] as int),
        vjCode: r['vj_code'] as String?,
        block: r['block'] as int?,
        originAtco: r['origin_atco'] as String?,
      );

  /// The trip the same bus works just before [d] (same block, same operator,
  /// same service day), as a departure from its last stop; null if none.
  Future<Departure?> previousInBlock(Departure d) => _use((db) async {
        final block = d.block;
        if (block == null) return null;
        final day = d.serviceDay;
        final rows = await db.rawQuery(_previousSql,
            [block, yyyymmdd(day), day.weekday - 1, d.route.noc, secondsSince(day, d.tripStart)]);
        return rows.isEmpty ? null : _departure(rows.first, day);
      });

  static const _previousSql = '''
    SELECT t.id AS trip_id, t.pattern_id, t.headsign, t.start_time, t.vj_code, t.block,
           p.direction, ps.idx, r.id AS route_id, r.short_name, a.noc,
           t.start_time + o.dep AS dep,
           (SELECT s0.atco FROM pattern_stops p0 JOIN stops s0 ON s0.id = p0.stop_id
            WHERE p0.pattern_id = t.pattern_id AND p0.idx = 0) AS origin_atco
    FROM trips t
    JOIN patterns p ON p.id = t.pattern_id
    JOIN routes r ON r.id = p.route_id
    JOIN agencies a ON a.id = r.agency_id
    JOIN pattern_stops ps ON ps.pattern_id = t.pattern_id
      AND ps.idx = (SELECT max(idx) FROM pattern_stops WHERE pattern_id = t.pattern_id)
    JOIN timing_offsets o ON o.timing_id = t.timing_id AND o.idx = ps.idx
    JOIN services sv ON sv.id = t.service_id
    LEFT JOIN service_exceptions e ON e.service_id = sv.id AND e.date = ?2
    WHERE t.block = ?1 AND a.noc = ?4 AND t.start_time < ?5
      AND (e.type = 1 OR (e.type IS NULL AND (sv.days & (1 << ?3)) != 0
           AND ?2 BETWEEN sv.start_date AND sv.end_date))
    ORDER BY t.start_time DESC LIMIT 1''';

  /// Box around every stop of the given patterns.
  Future<({double south, double west, double north, double east})?> patternBounds(Iterable<int> patternIds) => _use((db) async {
        final ids = patternIds.toSet().toList();
        if (ids.isEmpty) return null;
        final rows = await db.rawQuery('''
          SELECT min(s.lat) AS s, min(s.lon) AS w, max(s.lat) AS n, max(s.lon) AS e
          FROM pattern_stops ps JOIN stops s ON s.id = ps.stop_id
          WHERE ps.pattern_id IN (${List.filled(ids.length, '?').join(',')})''', ids);
        final r = rows.first;
        if (r['s'] == null) return null;
        return (
          south: (r['s'] as num).toDouble(),
          west: (r['w'] as num).toDouble(),
          north: (r['n'] as num).toDouble(),
          east: (r['e'] as num).toDouble(),
        );
      });

  static const _departuresSql = '''
    SELECT t.id AS trip_id, t.pattern_id, t.headsign, t.start_time, t.vj_code, t.block,
           p.direction, ps.idx, r.id AS route_id, r.short_name, a.noc,
           t.start_time + o.dep AS dep,
           (SELECT s0.atco FROM pattern_stops p0 JOIN stops s0 ON s0.id = p0.stop_id
            WHERE p0.pattern_id = ps.pattern_id AND p0.idx = 0) AS origin_atco
    FROM pattern_stops ps
    JOIN patterns p ON p.id = ps.pattern_id
    JOIN routes r ON r.id = p.route_id
    JOIN agencies a ON a.id = r.agency_id
    JOIN trips t ON t.pattern_id = ps.pattern_id
    JOIN timing_offsets o ON o.timing_id = t.timing_id AND o.idx = ps.idx
    JOIN services sv ON sv.id = t.service_id
    LEFT JOIN service_exceptions e ON e.service_id = sv.id AND e.date = ?2
    WHERE ps.stop_id = ?1 AND ps.pickup != 1
      AND ps.idx < (SELECT max(idx) FROM pattern_stops WHERE pattern_id = ps.pattern_id)
      AND t.start_time + o.dep BETWEEN ?4 AND ?5
      AND (e.type = 1 OR (e.type IS NULL AND (sv.days & (1 << ?3)) != 0
           AND ?2 BETWEEN sv.start_date AND sv.end_date))
    ORDER BY dep''';

  /// Box around every stop a bus passes before reaching [stopId], so live
  /// positions can be fetched for just the buses that could be heading there.
  Future<({double south, double west, double north, double east})?> upstreamBounds(
      int stopId) => _use((db) async {
        final rows = await db.rawQuery('''
          SELECT min(s.lat) AS s, min(s.lon) AS w, max(s.lat) AS n, max(s.lon) AS e
          FROM pattern_stops ps
          JOIN pattern_stops up ON up.pattern_id = ps.pattern_id AND up.idx <= ps.idx
          JOIN stops s ON s.id = up.stop_id
          WHERE ps.stop_id = ?''', [stopId]);
        final r = rows.first;
        if (r['s'] == null) return null;
        return (
          south: (r['s'] as num).toDouble(),
          west: (r['w'] as num).toDouble(),
          north: (r['n'] as num).toDouble(),
          east: (r['e'] as num).toDouble(),
        );
      });

  Future<TripGeometry?> tripGeometry(int tripId) => _use((db) async {
        final cached = _geomCache[tripId];
        if (cached != null) return cached;
        final trip = await db.rawQuery('''
          SELECT t.pattern_id, t.timing_id, p.shape_id FROM trips t
          JOIN patterns p ON p.id = t.pattern_id WHERE t.id = ?''', [tripId]);
        if (trip.isEmpty || trip.first['shape_id'] == null) return null;
        final shapeId = trip.first['shape_id'] as int;
        final shape = _shapeCache[shapeId] ??= await _loadShape(db, shapeId);
        final rows = await db.rawQuery('''
          SELECT ps.dist, o.arr, o.dep FROM pattern_stops ps
          JOIN timing_offsets o ON o.timing_id = ? AND o.idx = ps.idx
          WHERE ps.pattern_id = ? ORDER BY ps.idx''', [trip.first['timing_id'], trip.first['pattern_id']]);
        final geom = TripGeometry(
          shape: shape,
          shapeCum: cumulativeMetres(shape),
          stopDist: rows.map((r) => (r['dist'] as num?)?.toDouble() ?? 0).toList(),
          arrOffset: rows.map((r) => r['arr'] as int).toList(),
          depOffset: rows.map((r) => r['dep'] as int).toList(),
        );
        if (_geomCache.length > 300) _geomCache.clear();
        return _geomCache[tripId] = geom;
      });

  static Future<List<LatLng>> _loadShape(Database db, int shapeId) async {
    final rows = await db.query('shapes', where: 'id = ?', whereArgs: [shapeId]);
    return decodeShape(rows.first['points'] as Uint8List);
  }
}

/// Shapes are stored as little-endian int32 pairs of lat*1e5, lon*1e5.
List<LatLng> decodeShape(Uint8List blob) {
  final data = ByteData.sublistView(blob);
  return [
    for (var i = 0; i + 8 <= blob.length; i += 8)
      LatLng(data.getInt32(i, Endian.little) / 1e5, data.getInt32(i + 4, Endian.little) / 1e5),
  ];
}

int yyyymmdd(DateTime d) => d.year * 10000 + d.month * 100 + d.day;

/// GTFS times are wall-clock times on the service day and may exceed 24:00.
/// Building the DateTime from components keeps this right across clock changes.
DateTime atServiceTime(DateTime serviceDay, int seconds) =>
    DateTime(serviceDay.year, serviceDay.month, serviceDay.day, 0, 0, seconds);

/// Inverse of [atServiceTime]: wall-clock seconds of [t] measured from [serviceDay].
int secondsSince(DateTime serviceDay, DateTime t) {
  final dayDiff = DateTime.utc(t.year, t.month, t.day)
      .difference(DateTime.utc(serviceDay.year, serviceDay.month, serviceDay.day))
      .inDays;
  return dayDiff * 86400 + t.hour * 3600 + t.minute * 60 + t.second;
}

/// Sort "7", "7a", "52", "52A", "X5" the way people expect.
int compareRouteNames(String a, String b) {
  final re = RegExp(r'^([A-Za-z]*)(\d*)(.*)$');
  final ma = re.firstMatch(a)!, mb = re.firstMatch(b)!;
  final pa = ma.group(1)!, pb = mb.group(1)!;
  if (pa.isEmpty != pb.isEmpty) return pa.isEmpty ? -1 : 1;
  final c1 = pa.compareTo(pb);
  if (c1 != 0) return c1;
  final na = int.tryParse(ma.group(2)!) ?? 0, nb = int.tryParse(mb.group(2)!) ?? 0;
  if (na != nb) return na.compareTo(nb);
  return ma.group(3)!.toLowerCase().compareTo(mb.group(3)!.toLowerCase());
}
