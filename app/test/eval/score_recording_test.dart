// Scores the app's arrival predictions against a recording made by
// tools/record_live.py:
//
//   RECORDING=../recordings/2026-11-27_1600 flutter test test/eval/score_recording_test.dart
//
// 1. Ground truth: every bus is followed through the recording and the time
//    it actually passed each stop is worked out from its positions.
// 2. Replay: once a minute of recording time, the app's own estimate()
//    predicts every upcoming stop for every bus, exactly as on the phone.
// 3. Score: predictions are compared with the actual times, grouped by how
//    far ahead they were made, next to the plain timetable as a baseline.
// ignore_for_file: avoid_print
import 'dart:io';
import 'dart:math' as math;

import 'package:flutter_test/flutter_test.dart';
import 'package:open_bus/live/eta.dart';

import 'recording.dart';

/// Horizons are "how long before the bus actually arrived was this prediction made".
const buckets = [(0, 2), (2, 5), (5, 10), (10, 20), (20, 40)];

class Errors {
  final live = <double>[]; // seconds, predicted - actual
  final timetable = <double>[];
}

void main() {
  final dir = Platform.environment['RECORDING'];
  test('score live predictions against a recording', () async {
    final recording = await Recording.load(dir!);
    final rec = recording.dir;
    final snaps = recording.snaps;
    expect(snaps, isNotEmpty);
    final linked = recording.trips.length, stopsTimed = recording.stopsTimed;
    print('$linked buses linked to trips, $stopsTimed stop arrivals timed');

    // --- replay predictions once a minute ---------------------------------
    final errs = {for (final b in buckets) b: Errors()};
    DateTime? lastReplay;
    for (final (t, _) in snaps) {
      if (lastReplay != null && t.difference(lastReplay) < const Duration(seconds: 60)) continue;
      lastReplay = t;
      for (final trip in recording.trips) {
        final v = trip.positions[t];
        if (v == null) continue;
        for (final MapEntry(key: idx, value: actual) in trip.actual.entries) {
          final ahead = actual.difference(t).inSeconds / 60;
          if (ahead <= 0) continue;
          final bucket = buckets.where((b) => ahead >= b.$1 && ahead < b.$2).firstOrNull;
          if (bucket == null) continue;
          final d = trip.departure(idx);
          final scheduled = d.scheduled;
          final r = estimate(d, trip.geom, v, MatchKind.originTime, t);
          if (r is! EtaLive) continue; // the app would show nothing live for it
          errs[bucket]!.live.add(r.estimate.expected.difference(actual).inSeconds.toDouble());
          if (Platform.environment['DEBUG_SCORE'] != null && scheduled.difference(actual).inMinutes.abs() > 10) {
            print('DEBUG ${trip.route.noc} ${trip.route.shortName} trip ${trip.tripId} stop $idx/${trip.geom.stopDist.length}'
                ' start ${trip.start} sched $scheduled actual $actual at $t'
                ' stopDist ${trip.geom.stopDist[idx].round()} fixes ${trip.fixes.map((f) => '${f.$1.toIso8601String().substring(11, 19)}@${f.$2.round()}').join(' ')}');
          }
          errs[bucket]!.timetable.add(scheduled.difference(actual).inSeconds.toDouble());
        }
      }
    }

    // --- report -----------------------------------------------------------
    String row(String label, List<double> e) {
      if (e.isEmpty) return '  $label: no data';
      final abs = e.map((x) => x.abs()).toList()..sort();
      double pct(double p) => abs[math.min(abs.length - 1, (abs.length * p).floor())] / 60;
      final within1 = abs.where((x) => x <= 60).length / abs.length * 100;
      final within2 = abs.where((x) => x <= 120).length / abs.length * 100;
      final bias = e.reduce((a, b) => a + b) / e.length / 60;
      return '  ${label.padRight(9)} typical ${pct(0.5).toStringAsFixed(1)} min · 90% within ${pct(0.9).toStringAsFixed(1)} min'
          ' · ${within1.toStringAsFixed(0)}% within 1 min · ${within2.toStringAsFixed(0)}% within 2 min'
          ' · bias ${bias >= 0 ? '+' : ''}${bias.toStringAsFixed(1)} min';
    }

    final report = StringBuffer()
      ..writeln('Recording ${rec.path}')
      ..writeln('${snaps.length} snapshots, ${snaps.first.$1} to ${snaps.last.$1}')
      ..writeln('$linked buses linked to trips, $stopsTimed stop arrivals timed')
      ..writeln('(bias: + means predicted later than the bus came)')
      ..writeln();
    for (final b in buckets) {
      final e = errs[b]!;
      report
        ..writeln('Predicted ${b.$1}-${b.$2} min ahead (${e.live.length} predictions)')
        ..writeln(row('live', e.live))
        ..writeln(row('timetable', e.timetable));
    }
    print('\n$report');
    File('${rec.path}/score.txt').writeAsStringSync(report.toString());
    await recording.close();
  }, skip: dir == null ? 'set RECORDING to a recording folder' : null, timeout: const Timeout(Duration(minutes: 30)));
}
