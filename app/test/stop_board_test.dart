// StopBoard against a real database built by pipeline/build_db.py:
//   TIMETABLE_DB=/path/to/sheffield.sqlite flutter test test/stop_board_test.dart
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:open_bus/data/timetable_db.dart';
import 'package:open_bus/live/stop_board.dart';
import 'package:sqflite_common_ffi/sqflite_ffi.dart';

import 'support/timetable_fixture.dart';

void main() {
  final path = Platform.environment['TIMETABLE_DB'];
  final skip = path == null ? 'set TIMETABLE_DB to a built database' : null;

  test('without an API key the board still moves on: departures reload as time passes', () async {
    sqfliteFfiInit();
    databaseFactory = databaseFactoryFfi;
    final db = await TimetableDb.open(path!);
    final stop = (await db.stopByAtco('370022871'))!; // Church Street/High Street HS4
    var now = weekdayNoon((await db.meta('built_for'))!);
    final board = StopBoard(
      db: db,
      stop: stop,
      bods: null,
      clock: () => now,
      pollInterval: const Duration(milliseconds: 50),
    );
    await board.start();
    expect(board.rows, isNotEmpty);
    final firstAtNoon = board.rows.first.departure.scheduled;

    now = now.add(const Duration(hours: 2)); // the panel stays open; nothing is tapped
    await Future<void>.delayed(const Duration(milliseconds: 500));

    expect(board.rows, isNotEmpty);
    expect(board.rows.first.departure.scheduled.isAfter(firstAtNoon.add(const Duration(minutes: 90))), isTrue,
        reason: 'the list must not still show buses from two hours ago');
    expect(board.liveStatus, LiveStatus.off, reason: 'still timetable only, not an error');
    board.dispose();
    await db.close();
  }, skip: skip);
}
