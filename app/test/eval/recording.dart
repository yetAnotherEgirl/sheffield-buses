// Loads a recording made by tools/record_live.py and works out, for every bus
// that could be linked to a timetabled trip, where it was over time and when
// it actually passed each stop. Shared by the scorer and the experiments.
import 'dart:convert';
import 'dart:io';
import 'dart:math' as math;

import 'package:open_bus/data/geo.dart';
import 'package:open_bus/data/models.dart';
import 'package:open_bus/data/timetable_db.dart';
import 'package:open_bus/live/eta.dart';
import 'package:open_bus/live/siri_vm.dart';
import 'package:sqflite_common_ffi/sqflite_ffi.dart';

/// A bus seen in the recording, linked to its timetabled trip.
class TrackedTrip {
  TrackedTrip(this.tripId, this.route, this.serviceDay, this.start, this.geom, this.originAtco,
      {required this.patternId, required this.block, required this.vehicleRef, required this.stopIds});
  final int tripId;
  final RouteInfo route;
  final DateTime serviceDay;
  final DateTime start;
  final TripGeometry geom;
  final String originAtco;
  final int patternId;
  final int? block;
  final String? vehicleRef;

  /// Database stop id of each stop on the trip, in order.
  final List<int> stopIds;

  /// (time, metres along the route) from the bus's positions.
  final fixes = <(DateTime, double)>[];

  /// Positions as received, keyed by snapshot time.
  final positions = <DateTime, VehiclePosition>{};

  /// When the bus actually reached each stop (index -> time), where known.
  final actual = <int, DateTime>{};

  /// When each entry of [actual] could first have been known (the fix after it).
  final knownAt = <int, DateTime>{};

  Departure departure(int idx) => Departure(
        tripId: tripId,
        route: route,
        headsign: '',
        scheduled: start.add(Duration(seconds: geom.depOffset[idx])),
        serviceDay: serviceDay,
        stopIndex: idx,
        patternId: patternId,
        direction: null,
        tripStart: start,
        originAtco: originAtco,
      );
}

class Recording {
  Recording._(this.dir, this.raw, this.tdb, this.snaps, this.trips);
  final Directory dir;
  final Database raw;
  final TimetableDb tdb;
  final List<(DateTime, List<VehiclePosition>)> snaps;
  final List<TrackedTrip> trips;
  int stopsTimed = 0;

  Future<void> close() async {
    await raw.close();
    await tdb.close();
  }

  static Future<Recording> load(String path) async {
    sqfliteFfiInit();
    databaseFactory = databaseFactoryFfi;
    final rec = Directory(path).absolute;
    final dbPath = '${rec.path}/timetable.sqlite';
    final tdb = await TimetableDb.open(dbPath);
    final raw = await databaseFactoryFfi.openDatabase(dbPath, options: OpenDatabaseOptions(readOnly: true));

    // --- load snapshots -------------------------------------------------
    final files = Directory('${rec.path}/snapshots')
        .listSync()
        .whereType<File>()
        .where((f) => f.path.endsWith('.xml.gz'))
        .toList()
      ..sort((a, b) => a.path.compareTo(b.path));
    final snaps = <(DateTime, List<VehiclePosition>)>[];
    for (final f in files) {
      final xml = utf8.decode(gzip.decode(f.readAsBytesSync()));
      final m = RegExp(r'<ResponseTimestamp>([^<]+)').firstMatch(xml);
      if (m == null) continue;
      snaps.add((DateTime.parse(m.group(1)!).toLocal(), parseSiriVm(xml)));
    }

    // --- link buses to trips (route + scheduled start + starting stop) -----
    final trips = <String, TrackedTrip?>{};
    Future<TrackedTrip?> link(VehiclePosition v) async {
      final origin = v.originAimedDeparture?.toLocal();
      final line = v.lineName;
      if (origin == null || line == null || v.operatorRef == null || v.originRef == null) return null;
      final serviceDay = DateTime(origin.year, origin.month, origin.day);
      final secs = secondsSince(serviceDay, origin);
      final rows = await raw.rawQuery('''
        SELECT t.id, t.start_time, t.block, t.pattern_id, r.id AS route_id, r.short_name FROM trips t
        JOIN patterns p ON p.id = t.pattern_id JOIN routes r ON r.id = p.route_id
        JOIN agencies a ON a.id = r.agency_id
        JOIN pattern_stops ps ON ps.pattern_id = p.id AND ps.idx = 0
        JOIN stops s ON s.id = ps.stop_id
        JOIN services sv ON sv.id = t.service_id
        LEFT JOIN service_exceptions e ON e.service_id = sv.id AND e.date = ?
        WHERE a.noc = ? AND upper(r.short_name) = upper(?) AND s.atco = ?
          AND abs(t.start_time - ?) <= 90
          AND (e.type = 1 OR (e.type IS NULL AND (sv.days & (1 << ?)) != 0
               AND ? BETWEEN sv.start_date AND sv.end_date))''',
          [yyyymmdd(serviceDay), v.operatorRef, line, v.originRef, secs, serviceDay.weekday - 1, yyyymmdd(serviceDay)]);
      if (rows.length != 1) return null; // unknown or ambiguous: leave it out
      final r = rows.first;
      final geom = await tdb.tripGeometry(r['id'] as int);
      if (geom == null) return null;
      final stopIds = (await raw.rawQuery(
              'SELECT stop_id FROM pattern_stops WHERE pattern_id = ? ORDER BY idx', [r['pattern_id']]))
          .map((s) => s['stop_id'] as int)
          .toList();
      return TrackedTrip(
        r['id'] as int,
        RouteInfo(id: r['route_id'] as int, shortName: r['short_name'] as String, noc: v.operatorRef!),
        serviceDay,
        atServiceTime(serviceDay, r['start_time'] as int),
        geom,
        v.originRef!,
        patternId: r['pattern_id'] as int,
        block: r['block'] as int?,
        vehicleRef: v.vehicleRef,
        stopIds: stopIds,
      );
    }

    // --- follow every bus ---------------------------------------------------
    for (final (t, vehicles) in snaps) {
      for (final v in vehicles) {
        if (t.difference(v.recordedAt.toLocal()) > const Duration(seconds: 120)) continue;
        final key = '${v.operatorRef}/${v.vehicleRef}/${v.originAimedDeparture}';
        final trip = trips.containsKey(key) ? trips[key] : (trips[key] = await link(v));
        if (trip == null) continue;
        trip.positions[t] = v;
        final at = v.recordedAt.toLocal();
        if (trip.fixes.isNotEmpty && !at.isAfter(trip.fixes.last.$1)) continue; // same report again
        final cands = snapCandidates(trip.geom.shape, trip.geom.shapeCum, v.position, radius: 100);
        if (cands.isEmpty) continue;
        if (trip.fixes.isEmpty) {
          // First sighting: the pass of the route nearest to where the timetable
          // says the bus should be (as the app does).
          final expected = scheduledAlongAt(trip.geom, at.difference(trip.start).inSeconds.toDouble());
          cands.sort((a, b) => (a.along - expected).abs().compareTo((b.along - expected).abs()));
          trip.fixes.add((at, cands.first.along));
          continue;
        }
        // After that buses only move forwards, and no faster than 25 m/s.
        final (lastAt, last) = trip.fixes.last;
        final maxMove = 25.0 * at.difference(lastAt).inSeconds + 50;
        final forward = cands.where((c) => c.along >= last - 30 && c.along - last <= maxMove).toList();
        if (forward.isEmpty) continue;
        forward.sort((a, b) => a.along.compareTo(b.along));
        trip.fixes.add((at, math.max(last, forward.first.along)));
      }
    }

    // --- ground truth: when each stop was passed ----------------------------
    final linked = trips.values.whereType<TrackedTrip>().toList();
    final out = Recording._(rec, raw, tdb, snaps, linked);
    for (final trip in linked) {
      final f = trip.fixes;
      for (var i = 0; i < trip.geom.stopDist.length; i++) {
        final d = trip.geom.stopDist[i];
        for (var j = 1; j < f.length; j++) {
          if (f[j - 1].$2 <= d && f[j].$2 >= d) {
            final gap = f[j].$1.difference(f[j - 1].$1);
            if (gap > const Duration(seconds: 90)) break; // too coarse to time it
            final span = f[j].$2 - f[j - 1].$2;
            final frac = span <= 0 ? 0.0 : (d - f[j - 1].$2) / span;
            trip.actual[i] = f[j - 1].$1.add(gap * frac);
            trip.knownAt[i] = f[j].$1;
            out.stopsTimed++;
            break;
          }
        }
      }
    }
    return out;
  }
}
