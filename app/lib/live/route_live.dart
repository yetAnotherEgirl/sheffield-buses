import 'dart:async';

import 'package:flutter/foundation.dart';

import '../config.dart';
import '../data/models.dart';
import 'bods_client.dart';
import 'eta.dart';
import 'siri_vm.dart';
import 'stop_board.dart' show LiveStatus;

/// Live positions of every bus currently working one route.
class RouteLive extends ChangeNotifier {
  RouteLive({required this.route, required this.variants, required this.bods, DateTime Function()? clock})
      : _clock = clock ?? DateTime.now;

  final RouteInfo route;
  final List<RouteVariant> variants;
  final BodsClient? bods;
  final DateTime Function() _clock;

  List<VehiclePosition> vehicles = const [];
  LiveStatus status = LiveStatus.off;
  String? error;
  Timer? _timer;
  bool _busy = false;
  bool _disposed = false;

  void start() {
    if (bods == null) return;
    status = LiveStatus.loading;
    notifyListeners();
    refresh();
    _timer = Timer.periodic(livePollInterval, (_) => refresh());
  }

  void pause() => _timer?.cancel();

  void resume() {
    if (bods == null || _disposed) return;
    _timer?.cancel();
    refresh();
    _timer = Timer.periodic(livePollInterval, (_) => refresh());
  }

  Future<void> refresh() async {
    final client = bods;
    if (client == null || _busy || _disposed) return;
    final points = [for (final v in variants) ...v.shape];
    if (points.isEmpty) return;
    _busy = true;
    try {
      var s = 90.0, w = 180.0, n = -90.0, e = -180.0;
      for (final p in points) {
        if (p.latitude < s) s = p.latitude;
        if (p.latitude > n) n = p.latitude;
        if (p.longitude < w) w = p.longitude;
        if (p.longitude > e) e = p.longitude;
      }
      const pad = 0.005;
      final all = await client.vehicles(south: s - pad, west: w - pad, north: n + pad, east: e + pad);
      final now = _clock();
      vehicles = all.where((v) => isOnRoute(route, v) && now.difference(v.recordedAt.toLocal()) <= maxPositionAge).toList();
      status = LiveStatus.ok;
      error = null;
    } on BodsException catch (ex) {
      status = LiveStatus.error;
      error = ex.message;
      if (ex.badKey) _timer?.cancel();
    } catch (ex) {
      status = LiveStatus.error;
      error = 'Live positions unavailable';
      debugPrint('route live refresh failed: $ex');
    } finally {
      _busy = false;
      if (!_disposed) notifyListeners();
    }
  }

  @override
  void dispose() {
    _disposed = true;
    _timer?.cancel();
    super.dispose();
  }
}
