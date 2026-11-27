// Tries ideas for better arrival predictions against a recording:
//
//   RECORDING=../recordings/2026-11-27_1600 flutter test test/eval/experiments_test.dart
//
// Settings for each idea are tuned on the first half of the recording and
// scored on the second half only, so the results aren't flattered by tuning.
//
//   1  trend:   a bus that has been losing time keeps losing some of it
//   2  sensors: other buses' recent times over the road ahead (any route)
//   3  blocks:  a trip that hasn't started inherits the lateness of the bus
//               finishing the previous trip of the same block
//   4  tweaks:  how much earliness to trust; assume no movement since the report
// ignore_for_file: avoid_print
import 'dart:io';
import 'dart:math' as math;

import 'package:flutter_test/flutter_test.dart';
import 'package:open_bus/live/eta.dart';
import 'package:open_bus/data/timetable_db.dart' show yyyymmdd;

import 'recording.dart';

const buckets = [(0, 2), (2, 5), (5, 10), (10, 20), (20, 40)];
const trendWindows = [300, 600, 900]; // seconds
const sensorWindows = [600, 1200, 1800]; // seconds

double secs(DateTime t) => t.millisecondsSinceEpoch / 1000;

/// One prediction to be made: a bus at time t, a stop ahead of it.
class Case {
  Case(this.test, this.bucket, this.actual, this.now, this.sched, this.delay, this.age, this.tau, this.slopes, this.excess);
  final bool test;
  final int bucket;
  final double actual, now, sched, delay, age;

  /// Scheduled seconds from the bus's position to the stop.
  final double tau;

  /// Delay change per second over each of [trendWindows] (null if not enough history).
  final List<double?> slopes;

  /// Extra seconds other buses needed over the road ahead, for each sensor setting
  /// ([sensorWindows] x {their excess, travel time vs our schedule}).
  final List<double> excess;
}

class Params {
  const Params({this.early = 0.5, this.age = 0, this.k = 0, this.w = 0, this.alpha = 0, this.cfg = 0});
  final double early, age, k, alpha;
  final int w, cfg;
  Params copy({double? early, double? age, double? k, int? w, double? alpha, int? cfg}) => Params(
      early: early ?? this.early, age: age ?? this.age, k: k ?? this.k, w: w ?? this.w,
      alpha: alpha ?? this.alpha, cfg: cfg ?? this.cfg);
  @override
  String toString() => 'early×$early, age×$age, trend k=$k over ${trendWindows[w] ~/ 60} min, '
      'sensors α=$alpha (${sensorWindows[cfg % 3] ~/ 60} min, ${cfg < 3 ? 'their excess' : 'travel vs our schedule'})';
}

double predict(Case c, Params p) {
  final d = c.delay + p.age * c.age;
  var pred = c.sched + (d < 0 ? p.early * d : d);
  final s = c.slopes[p.w];
  if (s != null && p.k != 0) pred += (p.k * s * c.tau).clamp(-1200, 1200);
  pred += p.alpha * c.excess[p.cfg];
  return math.max(pred, c.now);
}

/// Mean absolute error, averaged over the buckets so each range counts equally.
double loss(List<Case> cases, Params p) {
  final sum = List.filled(buckets.length, 0.0), n = List.filled(buckets.length, 0);
  for (final c in cases) {
    sum[c.bucket] += (predict(c, p) - c.actual).abs();
    n[c.bucket]++;
  }
  var total = 0.0;
  for (var b = 0; b < buckets.length; b++) {
    total += n[b] == 0 ? 0 : sum[b] / n[b];
  }
  return total / buckets.length;
}

String stats(List<double> e) {
  if (e.isEmpty) return 'no data';
  final abs = e.map((x) => x.abs()).toList()..sort();
  double pct(double p) => abs[math.min(abs.length - 1, (abs.length * p).floor())] / 60;
  final within2 = abs.where((x) => x <= 120).length / abs.length * 100;
  final mean = abs.reduce((a, b) => a + b) / abs.length / 60;
  final bias = e.reduce((a, b) => a + b) / e.length / 60;
  return 'typical ${pct(0.5).toStringAsFixed(2)} · mean ${mean.toStringAsFixed(2)} · 90% ${pct(0.9).toStringAsFixed(1)}'
      ' · ${within2.toStringAsFixed(0)}% ≤2min · bias ${bias >= 0 ? '+' : ''}${bias.toStringAsFixed(2)}';
}

void main() {
  final dir = Platform.environment['RECORDING'];
  test('prediction experiments', () async {
    final rec = await Recording.load(dir!);
    final snaps = rec.snaps;
    final split = snaps.first.$1.add(snaps.last.$1.difference(snaps.first.$1) ~/ 2);
    final out = StringBuffer()
      ..writeln('Recording ${rec.dir.path}: ${rec.trips.length} trips, ${rec.stopsTimed} stop times')
      ..writeln('Tuned on ${snaps.first.$1} – $split, scored on $split – ${snaps.last.$1}')
      ..writeln('All figures in minutes; bias + means predicted later than the bus came.');

    // --- road segments other buses have driven -----------------------------
    // key: "stopA>stopB" -> (knownAt, tripId, travel seconds, their scheduled seconds)
    final segs = <String, List<(double, int, double, double)>>{};
    for (final tr in rec.trips) {
      for (var j = 0; j + 1 < tr.stopIds.length; j++) {
        final a = tr.actual[j], b = tr.actual[j + 1];
        if (a == null || b == null) continue;
        (segs['${tr.stopIds[j]}>${tr.stopIds[j + 1]}'] ??= []).add((
          secs(tr.knownAt[j + 1]!),
          tr.tripId,
          b.difference(a).inMilliseconds / 1000,
          (tr.geom.depOffset[j + 1] - tr.geom.depOffset[j]).toDouble(),
        ));
      }
    }
    double median(List<double> xs) => (xs..sort())[xs.length ~/ 2];

    // --- build the live cases ----------------------------------------------
    final cases = <Case>[];
    DateTime? lastReplay;
    for (final (t, _) in snaps) {
      if (lastReplay != null && t.difference(lastReplay) < const Duration(seconds: 60)) continue;
      lastReplay = t;
      final now = secs(t);
      for (final tr in rec.trips) {
        final v = tr.positions[t];
        if (v == null || tr.actual.isEmpty) continue;
        final g = tr.geom;
        final last = g.stopDist.length - 1;
        final r = estimate(tr.departure(last), g, v, MatchKind.originTime, t);
        if (r is! EtaLive) continue;
        final delay = r.estimate.delay.inSeconds.toDouble();
        final along = r.estimate.along;
        final recAt = secs(v.recordedAt.toLocal());
        final schedHere = scheduledOffsetAt(g, along);

        // 1: delay history from this bus's own earlier fixes.
        final start = secs(tr.start);
        final hist = [
          for (final (ft, fa) in tr.fixes)
            if (secs(ft) <= recAt && secs(ft) >= start) (secs(ft), secs(ft) - start - scheduledOffsetAt(g, fa)),
        ];
        final slopes = <double?>[
          for (final w in trendWindows)
            () {
              final old = hist.where((h) => h.$1 >= recAt - w).firstOrNull;
              if (old == null || recAt - old.$1 < w / 2) return null;
              return (delay - old.$2) / (recAt - old.$1);
            }(),
        ];

        // 2: excess time other buses needed on each segment ahead, as running sums.
        var s0 = 0;
        while (s0 + 1 < last && g.stopDist[s0 + 1] <= along) {
          s0++;
        }
        final prefix = List.generate(6, (_) => List.filled(last + 1, 0.0)); // prefix[cfg][idx]
        for (var j = s0; j < last; j++) {
          final len = g.stopDist[j + 1] - g.stopDist[j];
          final frac = j == s0 && len > 0 ? ((g.stopDist[j + 1] - along) / len).clamp(0.0, 1.0) : 1.0;
          final obs = segs['${tr.stopIds[j]}>${tr.stopIds[j + 1]}'] ?? const [];
          final ours = (g.depOffset[j + 1] - g.depOffset[j]).toDouble();
          for (var c = 0; c < 6; c++) {
            final w = sensorWindows[c % 3];
            final recent = [
              for (final o in obs)
                if (o.$2 != tr.tripId && o.$1 <= now && o.$1 >= now - w) c < 3 ? o.$3 - o.$4 : o.$3 - ours,
            ];
            prefix[c][j + 1] = prefix[c][j] + (recent.isEmpty ? 0 : frac * median(recent));
          }
        }

        for (final MapEntry(key: idx, value: act) in tr.actual.entries) {
          final ahead = (secs(act) - now) / 60;
          if (ahead <= 0 || along > g.stopDist[idx] + 40) continue;
          final b = buckets.indexWhere((b) => ahead >= b.$1 && ahead < b.$2);
          if (b < 0) continue;
          cases.add(Case(
            !t.isBefore(split), b, secs(act), now,
            start + g.depOffset[idx], delay, math.max(0, now - recAt),
            g.depOffset[idx] - schedHere, slopes,
            [for (var c = 0; c < 6; c++) idx > s0 ? prefix[c][idx] : 0],
          ));
        }
      }
    }
    final train = cases.where((c) => !c.test).toList(), testSet = cases.where((c) => c.test).toList();
    out.writeln('\nLive predictions: ${train.length} to tune, ${testSet.length} to score');

    // --- tune each idea on its own, then together --------------------------
    const base = Params();
    Params best(Iterable<Params> grid) {
      Params? bp;
      var bl = double.infinity;
      for (final p in grid) {
        final l = loss(train, p);
        if (l < bl) (bl, bp) = (l, p);
      }
      return bp!;
    }

    final p4 = best([for (final e in [0.0, 0.25, 0.5, 0.75, 1.0]) for (final a in [0.0, 0.5, 1.0]) base.copy(early: e, age: a)]);
    final p1 = best([for (final w in [0, 1, 2]) for (final k in [0.0, 0.25, 0.5, 0.75, 1.0, 1.5]) base.copy(k: k, w: w)]);
    final p2 = best([for (final c in [0, 1, 2, 3, 4, 5]) for (final a in [0.0, 0.25, 0.5, 0.75, 1.0]) base.copy(alpha: a, cfg: c)]);
    final all = best([
      for (final e in [p4.early - 0.25, p4.early, p4.early + 0.25].where((x) => x >= 0 && x <= 1))
        for (final k in [0.0, p1.k * 0.5, p1.k, p1.k * 1.5])
          for (final a in [0.0, p2.alpha * 0.5, p2.alpha, p2.alpha * 1.5])
            Params(early: e, age: p4.age, k: k, w: p1.w, alpha: a, cfg: p2.cfg),
    ]);

    final variants = {
      'current app': base,
      '4 tweaks': p4,
      '1 trend': p1,
      '2 sensors': p2,
      'all together': all,
    };
    out.writeln();
    for (final e in variants.entries) {
      out.writeln('${e.key.padRight(13)} ${e.value}');
    }
    out.writeln('\nScored on the second half (mean error, all ranges weighted equally):');
    for (final e in variants.entries) {
      out.writeln('  ${e.key.padRight(13)} ${(loss(testSet, e.value) / 60).toStringAsFixed(3)} min');
    }
    for (var b = 0; b < buckets.length; b++) {
      final inB = testSet.where((c) => c.bucket == b).toList();
      out.writeln('\n${buckets[b].$1}-${buckets[b].$2} min ahead (${inB.length})');
      for (final e in variants.entries) {
        out.writeln('  ${e.key.padRight(13)} ${stats([for (final c in inB) predict(c, e.value) - c.actual])}');
      }
    }

    // --- 3: trips whose bus is still finishing its previous trip ------------
    final byTrip = {for (final tr in rec.trips) tr.tripId: tr};
    final prevOf = <TrackedTrip, TrackedTrip>{};
    var sameVehicle = 0, withPrev = 0;
    for (final tr in rec.trips) {
      if (tr.block == null) continue;
      final day = tr.serviceDay;
      final rows = await rec.raw.rawQuery('''
        SELECT t.id FROM trips t JOIN services sv ON sv.id = t.service_id
        LEFT JOIN service_exceptions e ON e.service_id = sv.id AND e.date = ?
        WHERE t.block = ? AND t.start_time < ?
          AND (e.type = 1 OR (e.type IS NULL AND (sv.days & (1 << ?)) != 0
               AND ? BETWEEN sv.start_date AND sv.end_date))
        ORDER BY t.start_time DESC LIMIT 1''',
          [yyyymmdd(day), tr.block, tr.start.difference(day).inSeconds, day.weekday - 1, yyyymmdd(day)]);
      final prev = rows.isEmpty ? null : byTrip[rows.first['id'] as int];
      if (prev == null) continue;
      withPrev++;
      if (prev.vehicleRef != null && prev.vehicleRef == tr.vehicleRef) sameVehicle++;
      prevOf[tr] = prev;
    }
    out.writeln('\n3 blocks: $withPrev tracked trips whose previous block trip was also tracked; '
        'same vehicle on both in $sameVehicle (${withPrev == 0 ? 0 : (sameVehicle * 100 / withPrev).round()}%)');

    // (test half?, bucket, actual, timetable, predicted end of previous trip, our scheduled start, scheduled)
    final blockCases = <(bool, int, double, double, double, double)>[];
    lastReplay = null;
    for (final (t, _) in snaps) {
      if (lastReplay != null && t.difference(lastReplay) < const Duration(seconds: 60)) continue;
      lastReplay = t;
      final now = secs(t);
      for (final MapEntry(key: tr, value: prev) in prevOf.entries) {
        if (tr.fixes.isNotEmpty && !tr.fixes.first.$1.isAfter(t)) continue; // already under way: live covers it
        if (prev.vehicleRef != tr.vehicleRef) continue; // the block lied; the app couldn't know, but skip noise
        final v = prev.positions[t];
        if (v == null) continue;
        final last = prev.geom.stopDist.length - 1;
        final r = estimate(prev.departure(last), prev.geom, v, MatchKind.originTime, t);
        final prevEnd = switch (r) { EtaLive(:final estimate) => secs(estimate.expected), EtaDeparted() => now, _ => null };
        if (prevEnd == null) continue;
        for (final MapEntry(key: idx, value: act) in tr.actual.entries) {
          final ahead = (secs(act) - now) / 60;
          if (ahead <= 0) continue;
          final b = buckets.indexWhere((b) => ahead >= b.$1 && ahead < b.$2);
          if (b < 0) continue;
          blockCases.add((!t.isBefore(split), b, secs(act), secs(tr.start) + tr.geom.depOffset[idx], prevEnd, secs(tr.start)));
        }
      }
    }
    double blockPred((bool, int, double, double, double, double) c, double turn) {
      final startDelay = math.max(0.0, c.$5 + turn - c.$6);
      return c.$4 + startDelay;
    }

    double blockLoss(bool testHalf, double turn) {
      final xs = blockCases.where((c) => c.$1 == testHalf).toList();
      return xs.isEmpty ? 0 : xs.map((c) => (blockPred(c, turn) - c.$3).abs()).reduce((a, b) => a + b) / xs.length;
    }

    final turns = <double>[0, 60, 120, 180, 300, 420];
    final bestTurn = turns.reduce((a, b) => blockLoss(false, a) <= blockLoss(false, b) ? a : b);
    out.writeln('${blockCases.where((c) => !c.$1).length} to tune, ${blockCases.where((c) => c.$1).length} to score;'
        ' best minimum turnaround ${bestTurn ~/ 60} min');
    for (var b = 0; b < buckets.length; b++) {
      final inB = blockCases.where((c) => c.$1 && c.$2 == b).toList();
      out.writeln('\n${buckets[b].$1}-${buckets[b].$2} min ahead (${inB.length})');
      out.writeln('  timetable     ${stats([for (final c in inB) c.$4 - c.$3])}');
      out.writeln('  block chain   ${stats([for (final c in inB) blockPred(c, bestTurn) - c.$3])}');
    }

    print('\n$out');
    File('${rec.dir.path}/experiments.txt').writeAsStringSync(out.toString());
    await rec.close();
  }, skip: dir == null ? 'set RECORDING to a recording folder' : null, timeout: const Timeout(Duration(minutes: 60)));
}

