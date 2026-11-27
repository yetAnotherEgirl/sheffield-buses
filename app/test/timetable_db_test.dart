// Runs the app's queries against a real database built by pipeline/build_db.py:
//   TIMETABLE_DB=/path/to/sheffield.sqlite flutter test test/timetable_db_test.dart
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:open_bus/data/timetable_db.dart';
import 'package:sqflite_common_ffi/sqflite_ffi.dart';

void main() {
  final path = Platform.environment['TIMETABLE_DB'];
  final skip = path == null ? 'set TIMETABLE_DB to a built database' : null;

  late TimetableDb db;
  setUpAll(() async {
    if (path == null) return;
    sqfliteFfiInit();
    databaseFactory = databaseFactoryFfi;
    db = await TimetableDb.open(path);
  });

  test('loads map stops', () async {
    final stops = await db.areaStops();
    expect(stops.length, greaterThan(2000));
  }, skip: skip);

  test('city centre stop lists First and Stagecoach departures together', () async {
    final stop = (await db.stopByAtco('370022871'))!; // Church Street/High Street HS4
    final routes = await db.routesForStop(stop.id);
    expect(routes.map((r) => r.noc).toSet(), {'FSYO', 'SYRK'});

    final built = DateTime.parse((await db.meta('built_for'))!);
    var day = built;
    while (day.weekday > 5) {
      day = day.add(const Duration(days: 1));
    }
    final from = DateTime(day.year, day.month, day.day, 12);
    final deps = await db.departures(stop.id, from, const Duration(minutes: 90));
    expect(deps.length, greaterThan(5));
    expect(deps.map((d) => d.route.noc).toSet(), {'FSYO', 'SYRK'});
    expect(deps.first.scheduled.isBefore(from), isFalse);
    for (var i = 1; i < deps.length; i++) {
      expect(deps[i].scheduled.isBefore(deps[i - 1].scheduled), isFalse);
    }

    final geom = (await db.tripGeometry(deps.first.tripId))!;
    expect(geom.shape.length, greaterThan(2));
    expect(geom.stopDist.length, geom.depOffset.length);
    expect(geom.stopDist[deps.first.stopIndex], lessThanOrEqualTo(geom.length + 1));
  }, skip: skip);

  test('late-evening window includes trips that run past midnight', () async {
    final stop = (await db.stopByAtco('370022871'))!;
    final built = DateTime.parse((await db.meta('built_for'))!);
    final from = DateTime(built.year, built.month, built.day, 23, 50);
    final deps = await db.departures(stop.id, from, const Duration(minutes: 90));
    for (final d in deps) {
      expect(d.scheduled.isBefore(from), isFalse);
    }
  }, skip: skip);

  test('route search finds both operators\' 25 and puts exact matches first', () async {
    final results = await db.searchRoutes('25');
    expect(results, isNotEmpty);
    final exact = results.takeWhile((r) => r.route.shortName == '25').toList();
    expect(exact.map((r) => r.route.noc).toSet(), {'FSYO', 'SYRK'});
    expect(exact.first.headsigns, isNotEmpty);
    // Prefix search: "5" finds 52A as well.
    final five = await db.searchRoutes('5', limit: 50);
    expect(five.map((r) => r.route.shortName), contains('52A'));
    expect(await db.searchRoutes('%'), isEmpty);
  }, skip: skip);

  test('route variants give each direction with stops and a shape', () async {
    final route = (await db.searchRoutes('52A')).first.route;
    final variants = await db.routeVariants(route);
    expect(variants.length, 2);
    expect(variants.map((v) => v.direction).toSet().length, 2);
    for (final v in variants) {
      expect(v.stops.length, greaterThan(10));
      expect(v.shape.length, greaterThan(10));
      expect(v.headsign, isNotEmpty);
    }
  }, skip: skip);

  test('previous trip in a block is the same operator, earlier, ending near where this one starts', () async {
    final stop = (await db.stopByAtco('370022871'))!;
    final built = DateTime.parse((await db.meta('built_for'))!);
    final from = DateTime(built.year, built.month, built.day, 12);
    final deps = await db.departures(stop.id, from, const Duration(minutes: 90));
    var found = 0;
    for (final d in deps.where((d) => d.block != null)) {
      final p = await db.previousInBlock(d);
      if (p == null) continue;
      found++;
      expect(p.route.noc, d.route.noc);
      expect(p.tripStart.isBefore(d.tripStart), isTrue);
      expect(p.scheduled.isAfter(d.tripStart), isFalse, reason: 'previous trip ends before this one starts');
      expect(d.tripStart.difference(p.scheduled), lessThan(const Duration(hours: 3)));
    }
    expect(found, greaterThan(5));
    expect(await db.patternBounds(deps.map((d) => d.patternId)), isNotNull);
  }, skip: skip);

  test('route names sort naturally', () {
    final names = ['X5', '52A', '7', '52', '120', '7a'];
    names.sort(compareRouteNames);
    expect(names, ['7', '7a', '52', '52A', '120', 'X5']);
  });

  test('service times past midnight land on the next calendar day', () {
    final day = DateTime(2026, 11, 27);
    expect(atServiceTime(day, 25 * 3600 + 60), DateTime(2026, 11, 28, 1, 1));
    expect(secondsSince(day, DateTime(2026, 11, 28, 1, 1)), 25 * 3600 + 60);
  });
}
