import 'dart:typed_data';

import 'package:latlong2/latlong.dart';
import 'package:sqflite/sqflite.dart';

import 'geo.dart';
import 'models.dart';

/// Read-only access to the timetable database built by pipeline/build_db.py.
class TimetableDb {
  TimetableDb(this._db);

  final Database _db;
  final Map<int, TripGeometry> _geomCache = {};
  final Map<int, List<LatLng>> _shapeCache = {};

  static Future<TimetableDb> open(String path) async =>
      TimetableDb(await openDatabase(path, readOnly: true, singleInstance: false));

  Future<void> close() => _db.close();

  Future<String?> meta(String key) async {
    final rows = await _db.query('meta', where: 'key = ?', whereArgs: [key]);
    return rows.isEmpty ? null : rows.first['value'] as String;
  }

  /// Stops inside the app's area (the ones drawn on the map).
  Future<List<Stop>> areaStops() async {
    final rows = await _db.query('stops', where: 'in_area = 1');
    return rows.map(Stop.fromRow).toList();
  }

  Future<Stop?> stopByAtco(String atco) async {
    final rows = await _db.query('stops', where: 'atco = ?', whereArgs: [atco]);
    return rows.isEmpty ? null : Stop.fromRow(rows.first);
  }

  Future<List<Stop>> searchStops(String text, {int limit = 40}) async {
    final q = '%${text.trim().replaceAll('%', '').replaceAll('_', '')}%';
    final rows = await _db.query('stops',
        where: 'in_area = 1 AND (name LIKE ? OR locality LIKE ? OR indicator LIKE ?)',
        whereArgs: [q, q, q],
        orderBy: 'name, indicator',
        limit: limit);
    return rows.map(Stop.fromRow).toList();
  }

  Future<List<RouteInfo>> routesForStop(int stopId) async {
    final rows = await _db.rawQuery('''
      SELECT r.id, r.short_name, a.noc FROM route_stops rs
      JOIN routes r ON r.id = rs.route_id JOIN agencies a ON a.id = r.agency_id
      WHERE rs.stop_id = ?''', [stopId]);
    final routes = rows
        .map((r) => RouteInfo(
            id: r['id'] as int, shortName: r['short_name'] as String, noc: r['noc'] as String))
        .toList();
    routes.sort((a, b) => compareRouteNames(a.shortName, b.shortName));
    return routes;
  }

  /// Scheduled departures from [stopId] between [from] and [from] + [window].
  /// Includes trips that belong to yesterday's service but run after midnight.
  Future<List<Departure>> departures(int stopId, DateTime from, Duration window) async {
    final out = <Departure>[];
    final today = DateTime(from.year, from.month, from.day);
    for (final day in [today.subtract(const Duration(days: 1)), today]) {
      final serviceDay = DateTime(day.year, day.month, day.day);
      final start = secondsSince(serviceDay, from);
      final end = start + window.inSeconds;
      if (end < 0) continue;
      // ?1 stop, ?2 date, ?3 weekday bit (Monday = 0), ?4..?5 time window
      final rows = await _db.rawQuery(
          _departuresSql, [stopId, yyyymmdd(serviceDay), serviceDay.weekday - 1, start, end]);
      for (final r in rows) {
        final route = RouteInfo(
            id: r['route_id'] as int, shortName: r['short_name'] as String, noc: r['noc'] as String);
        out.add(Departure(
          tripId: r['trip_id'] as int,
          route: route,
          headsign: r['headsign'] as String,
          scheduled: atServiceTime(serviceDay, r['dep'] as int),
          serviceDay: serviceDay,
          stopIndex: r['idx'] as int,
          patternId: r['pattern_id'] as int,
          direction: r['direction'] as int?,
          tripStart: atServiceTime(serviceDay, r['start_time'] as int),
          vjCode: r['vj_code'] as String?,
          block: r['block'] as int?,
        ));
      }
    }
    out.sort((a, b) => a.scheduled.compareTo(b.scheduled));
    return out;
  }

  static const _departuresSql = '''
    SELECT t.id AS trip_id, t.pattern_id, t.headsign, t.start_time, t.vj_code, t.block,
           p.direction, ps.idx, r.id AS route_id, r.short_name, a.noc,
           t.start_time + o.dep AS dep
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
      int stopId) async {
    final rows = await _db.rawQuery('''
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
  }

  Future<TripGeometry?> tripGeometry(int tripId) async {
    final cached = _geomCache[tripId];
    if (cached != null) return cached;
    final trip = await _db.rawQuery('''
      SELECT t.pattern_id, t.timing_id, p.shape_id FROM trips t
      JOIN patterns p ON p.id = t.pattern_id WHERE t.id = ?''', [tripId]);
    if (trip.isEmpty || trip.first['shape_id'] == null) return null;
    final shapeId = trip.first['shape_id'] as int;
    final shape = _shapeCache[shapeId] ??= await _loadShape(shapeId);
    final rows = await _db.rawQuery('''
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
  }

  Future<List<LatLng>> _loadShape(int shapeId) async {
    final rows = await _db.query('shapes', where: 'id = ?', whereArgs: [shapeId]);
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
