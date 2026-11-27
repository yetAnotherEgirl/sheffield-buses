// Runs the departure board against a saved real SIRI-VM response:
//   TIMETABLE_DB=sheffield.sqlite LIVE_SNAPSHOT=snap.xml flutter test test/live_snapshot_test.dart
// The database and snapshot should come from the same day.
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:open_bus/data/timetable_db.dart';
import 'package:open_bus/live/bods_client.dart';
import 'package:open_bus/live/eta.dart';
import 'package:open_bus/live/stop_board.dart';
import 'package:sqflite_common_ffi/sqflite_ffi.dart';

void main() {
  final dbPath = Platform.environment['TIMETABLE_DB'];
  final snapPath = Platform.environment['LIVE_SNAPSHOT'];
  final skip = dbPath == null || snapPath == null ? 'set TIMETABLE_DB and LIVE_SNAPSHOT' : null;

  test('real snapshot gives live times at busy stops', () async {
    sqfliteFfiInit();
    databaseFactory = databaseFactoryFfi;
    final db = await TimetableDb.open(dbPath!);
    final xml = await File(snapPath!).readAsString();
    final taken = DateTime.parse(RegExp(r'<ResponseTimestamp>([^<]+)').firstMatch(xml)!.group(1)!).toLocal();
    final bods = BodsClient('test', client: MockClient((_) async => http.Response(xml, 200)));

    var liveTotal = 0;
    for (final atco in ['370022871', '370022880', '370010128', '370023697']) {
      final stop = await db.stopByAtco(atco);
      if (stop == null) continue;
      final board = StopBoard(db: db, stop: stop, bods: bods, clock: () => taken);
      await board.start();
      board.dispose();
      final live = board.rows.where((r) => r.live != null).toList();
      liveTotal += live.length;
      // ignore: avoid_print
      print('${stop.title}: ${board.rows.length} departures, ${live.length} live, status ${board.liveStatus}');
      for (final r in live.take(8)) {
        final d = r.departure;
        // ignore: avoid_print
        print('   ${r.live!.matchedBy == MatchKind.previousTrip ? '↻' : ' '}${d.route.noc} ${d.route.shortName.padRight(4)} sched ${d.scheduled.toIso8601String().substring(11, 16)}'
            ' -> ${r.time.toIso8601String().substring(11, 16)} (delay ${r.live!.delay.inSeconds}s, ${r.live!.matchedBy.name})');
      }
      expect(board.liveStatus, LiveStatus.ok);
    }
    expect(liveTotal, greaterThan(3));
  }, skip: skip);
}
