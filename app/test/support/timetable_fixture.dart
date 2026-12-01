// Helpers for tests that swap one timetable build for another.
import 'dart:io';

import 'package:open_bus/data/timetable_sync.dart';
import 'package:path/path.dart' as p;
import 'package:sqflite_common_ffi/sqflite_ffi.dart';

/// Headsigns in [renumberedCopy] start with this, so a screen showing the
/// new build can be told from one still showing the old.
const newBuildMark = 'NEWBUILD ';

/// A copy of the database at [source] as a later pipeline build might number
/// it: every stop and route id reversed (so an old id names a different real
/// stop or route), trip ids shifted, and headsigns marked with [newBuildMark].
/// Also, as if they had gone from the timetable, the route [dropRouteId]
/// (an id in [source]) is renamed, and the stop [dropAtco] gets a new code.
Future<String> renumberedCopy(String source, Directory dir, {int? dropRouteId, String? dropAtco}) async {
  sqfliteFfiInit();
  final path = p.join(dir.path, 'renumbered.sqlite');
  await File(source).copy(path);
  final db = await databaseFactoryFfi.openDatabase(path);
  const off = 1000000;
  final m = (await db.rawQuery('SELECT max(id) + 1 AS m FROM stops')).first['m'] as int;
  final r = (await db.rawQuery('SELECT max(id) + 1 AS m FROM routes')).first['m'] as int;
  await db.transaction((t) async {
    if (dropRouteId != null) {
      await t.rawUpdate("UPDATE routes SET short_name = 'ZZ9' WHERE id = ?", [dropRouteId]);
    }
    if (dropAtco != null) {
      await t.rawUpdate("UPDATE stops SET atco = 'GONE' || atco WHERE atco = ?", [dropAtco]);
    }
    // Two steps each, so primary keys never collide on the way.
    await t.rawUpdate('UPDATE stops SET id = id + $off');
    await t.rawUpdate('UPDATE stops SET id = $m - (id - $off)');
    await t.rawUpdate('UPDATE pattern_stops SET stop_id = $m - stop_id');
    await t.rawUpdate('UPDATE routes SET id = id + $off');
    await t.rawUpdate('UPDATE routes SET id = $r - (id - $off)');
    await t.rawUpdate('UPDATE patterns SET route_id = $r - route_id');
    await t.rawUpdate('UPDATE route_stops SET stop_id = stop_id + $off, route_id = route_id + $off');
    await t.rawUpdate('UPDATE route_stops SET stop_id = $m - (stop_id - $off), route_id = $r - (route_id - $off)');
    await t.rawUpdate('UPDATE trips SET id = id + 500000');
    await t.rawUpdate("UPDATE trips SET headsign = '$newBuildMark' || headsign");
  });
  await db.close();
  return path;
}

/// A [TimetableSync] that "downloads" the given paths in turn (null: the
/// installed one is current), or throws while [failWith] is set.
class FakeSync extends TimetableSync {
  FakeSync(this.updates, {this.installed});

  final List<String?> updates;
  String? installed;
  Object? failWith;
  int calls = 0;
  int discarded = 0;

  @override
  Future<void> discardInstalled() async {
    discarded++;
    installed = null;
  }

  @override
  Future<String?> installedPath() async => installed;

  @override
  Future<String?> update() async {
    calls++;
    if (failWith case final e?) throw e;
    return updates.isEmpty ? null : updates.removeAt(0);
  }
}

/// First weekday at or after the day [builtFor] (YYYY-MM-DD), at noon.
DateTime weekdayNoon(String builtFor) {
  var day = DateTime.parse(builtFor);
  while (day.weekday > 5) {
    day = day.add(const Duration(days: 1));
  }
  return DateTime(day.year, day.month, day.day, 12);
}
