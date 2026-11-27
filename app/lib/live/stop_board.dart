import 'dart:async';

import 'package:flutter/foundation.dart';

import '../config.dart';
import '../data/models.dart';
import '../data/timetable_db.dart';
import 'bods_client.dart';
import 'eta.dart';
import 'siri_vm.dart';

/// One row of the departure board.
class BoardRow {
  const BoardRow(this.departure, this.live);
  final Departure departure;
  final LiveEstimate? live;

  DateTime get time => live?.expected ?? departure.scheduled;
}

enum LiveStatus { off, loading, ok, error }

/// Departure board for one stop: timetable plus live estimates, refreshed
/// while it is open and the app is in the foreground.
class StopBoard extends ChangeNotifier {
  StopBoard({
    required this.db,
    required this.stop,
    required this.bods,
    DateTime Function()? clock,
  }) : _clock = clock ?? DateTime.now;

  final TimetableDb db;
  final Stop stop;
  final BodsClient? bods;
  final DateTime Function() _clock;

  List<RouteInfo> routes = const [];
  List<BoardRow> rows = const [];
  List<LiveEstimate> liveVehicles = const [];
  LiveStatus liveStatus = LiveStatus.off;
  String? liveError;
  DateTime? lastLiveUpdate;
  bool loaded = false;

  List<Departure> _departures = const [];
  Map<int, EtaResult> _results = const {};
  ({double south, double west, double north, double east})? _bounds;
  Timer? _timer;
  bool _paused = false;
  bool _busy = false;
  bool _disposed = false;
  DateTime _lastTimetableLoad = DateTime(2000);

  Future<void> start() async {
    routes = await db.routesForStop(stop.id);
    _bounds = await db.upstreamBounds(stop.id);
    await _loadTimetable();
    loaded = true;
    _notify();
    if (bods != null) {
      liveStatus = LiveStatus.loading;
      _notify();
      await refresh();
      _schedule();
    }
  }

  void pause() {
    _paused = true;
    _timer?.cancel();
  }

  void resume() {
    if (!_paused) return;
    _paused = false;
    if (bods != null) {
      refresh();
      _schedule();
    }
  }

  void _schedule() {
    _timer?.cancel();
    _timer = Timer.periodic(livePollInterval, (_) => refresh());
  }

  Future<void> _loadTimetable() async {
    final now = _clock();
    // Start 30 minutes back so late-running buses are still listed.
    _departures = await db.departures(
        stop.id, now.subtract(const Duration(minutes: 30)), departuresWindow + const Duration(minutes: 30));
    _lastTimetableLoad = now;
    _rebuildRows();
  }

  /// Fetches live positions and recomputes the board.
  Future<void> refresh() async {
    if (_busy || _disposed) return;
    _busy = true;
    try {
      final now = _clock();
      if (now.difference(_lastTimetableLoad) > const Duration(minutes: 1)) await _loadTimetable();
      final client = bods;
      final b = _bounds;
      if (client == null || b == null) return;
      const pad = 0.005;
      final vehicles = await client.vehicles(
          south: b.south - pad, west: b.west - pad, north: b.north + pad, east: b.east + pad);
      final fresh = vehicles
          .where((v) => now.difference(v.recordedAt.toLocal()) <= maxPositionAge)
          .toList();
      _results = await _match(fresh, now);
      liveStatus = LiveStatus.ok;
      liveError = null;
      lastLiveUpdate = now;
      _rebuildRows();
    } on BodsException catch (e) {
      liveStatus = LiveStatus.error;
      liveError = e.message;
      if (e.badKey) _timer?.cancel();
    } catch (e) {
      liveStatus = LiveStatus.error;
      liveError = 'Live times unavailable';
      debugPrint('live refresh failed: $e');
    } finally {
      _busy = false;
      _notify();
    }
  }

  /// Pairs vehicles with departures. Each vehicle and each departure is used
  /// at most once; journey-code matches beat origin-time matches, which beat
  /// matches on position alone, and within a kind the smallest delay wins.
  Future<Map<int, EtaResult>> _match(List<VehiclePosition> vehicles, DateTime now) async {
    final cands = <({Departure d, VehiclePosition v, EtaResult r, MatchKind k, int score})>[];
    for (final d in _departures) {
      for (final v in vehicles) {
        final kind = identityMatch(d, v);
        if (kind == null) continue;
        final geom = await db.tripGeometry(d.tripId);
        if (geom == null) continue;
        final r = estimate(d, geom, v, kind, now);
        if (r == null) continue;
        if (r is EtaDeparted && kind == MatchKind.position) continue; // too ambiguous
        final delay = r is EtaLive ? r.estimate.delay.inSeconds.abs() : 0;
        cands.add((d: d, v: v, r: r, k: kind, score: kind.index * 100000 + delay));
      }
    }
    cands.sort((a, b) => a.score.compareTo(b.score));
    final usedTrips = <int>{}, usedVehicles = <String>{};
    final out = <int, EtaResult>{};
    for (final c in cands) {
      if (usedTrips.contains(c.d.tripId) || usedVehicles.contains(c.v.key)) continue;
      usedTrips.add(c.d.tripId);
      usedVehicles.add(c.v.key);
      out[c.d.tripId] = c.r;
    }
    return out;
  }

  void _rebuildRows() {
    final now = _clock();
    final out = <BoardRow>[];
    final live = <LiveEstimate>[];
    for (final d in _departures) {
      final r = _results[d.tripId];
      if (r is EtaDeparted) continue;
      final est = r is EtaLive ? r.estimate : null;
      if (est == null && d.scheduled.isBefore(now.subtract(const Duration(minutes: 2)))) continue;
      if (d.scheduled.isAfter(now.add(departuresWindow)) && est == null) continue;
      out.add(BoardRow(d, est));
      if (est != null) live.add(est);
    }
    out.sort((a, b) => a.time.compareTo(b.time));
    rows = out;
    liveVehicles = live;
  }

  void _notify() {
    if (!_disposed) notifyListeners();
  }

  @override
  void dispose() {
    _disposed = true;
    _timer?.cancel();
    super.dispose();
  }
}
