// Swapping in a newer timetable while the app is running. Uses a real
// database built by pipeline/build_db.py and a renumbered copy of it:
//   TIMETABLE_DB=/path/to/sheffield.sqlite flutter test test/timetable_swap_test.dart
import 'dart:io';

import 'package:material_ui/material_ui.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:open_bus/app_state.dart';
import 'package:open_bus/data/models.dart';
import 'package:open_bus/data/timetable_db.dart';
import 'package:open_bus/ui/map_screen.dart';
import 'package:open_bus/ui/route_sheet.dart';
import 'package:open_bus/ui/stop_sheet.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:sqflite_common_ffi/sqflite_ffi.dart';

import 'support/timetable_fixture.dart';

const hs4 = '370022871'; // Church Street/High Street HS4

void main() {
  final pathA = Platform.environment['TIMETABLE_DB'];
  final skip = pathA == null ? 'set TIMETABLE_DB to a built database' : null;

  late Directory tmp;
  late String pathB;
  late int droppedRouteId;
  late String droppedAtco;
  late DateTime noon;

  setUpAll(() async {
    if (pathA == null) return;
    sqfliteFfiInit();
    databaseFactory = databaseFactoryFfi;
    tmp = await Directory.systemTemp.createTemp('timetable_swap');
    final a = await TimetableDb.open(pathA);
    // A route and a stop that "disappear" in the new build: an unambiguous
    // route away from HS4, and a stop in the area that is not HS4.
    final routes = await a.routeKeys();
    final hs4Routes = {for (final r in await a.routesForStop((await a.stopByAtco(hs4))!.id)) r.id};
    droppedRouteId = routes
        .where((r) => !hs4Routes.contains(r.id) && r.atcos.isNotEmpty)
        .where((r) => routes.where((o) => o.noc == r.noc && o.shortName == r.shortName).length == 1)
        .first
        .id;
    droppedAtco = (await a.areaStops()).firstWhere((s) => s.atco != hs4).atco;
    noon = weekdayNoon((await a.meta('built_for'))!);
    await a.close();
    pathB = await renumberedCopy(pathA, tmp, dropRouteId: droppedRouteId, dropAtco: droppedAtco);
  });

  tearDownAll(() async {
    if (pathA != null) await tmp.delete(recursive: true);
  });

  /// An AppState with the original build open, then swapped for the renumbered one.
  Future<(AppState, FakeSync)> openA({Duration retireAfter = Duration.zero}) async {
    final sync = FakeSync([pathA, pathB]);
    final app = AppState(sync: sync, retireAfter: retireAfter);
    await app.updateTimetable();
    expect(app.db, isNotNull);
    return (app, sync);
  }

  group('stable keys across builds', () {
    test('the fixture really renumbers: an old stop id names another stop in the new build', () async {
      final a = await TimetableDb.open(pathA!);
      final b = await TimetableDb.open(pathB);
      final stopA = (await a.stopByAtco(hs4))!;
      final stopB = (await b.stopByAtco(hs4))!;
      expect(stopB.id, isNot(stopA.id));
      final atcosForOldId = {for (final s in (await b.stopsByAtco()).values) if (s.id == stopA.id) s.atco};
      expect(atcosForOldId, isNot(contains(hs4)));
      await a.close();
      await b.close();
    }, skip: skip);

    test('stops are re-resolved by ATCO code; a stop that has gone resolves to null', () async {
      final (app, _) = await openA();
      final heldA = app.stops.firstWhere((s) => s.atco == hs4);
      final gone = app.stops.firstWhere((s) => s.atco == droppedAtco);
      final routesA = {for (final r in await app.db!.routesForStop(heldA.id)) (r.noc, r.shortName)};

      await app.updateTimetable(); // swap to the renumbered build
      expect(app.generation, 2);
      final now = app.resolveStop(heldA)!;
      expect(now.atco, hs4);
      expect(now.id, isNot(heldA.id));
      expect({for (final r in await app.db!.routesForStop(now.id)) (r.noc, r.shortName)}, routesA);
      expect(app.resolveStop(gone), isNull);
      app.dispose();
    }, skip: skip);

    test('every route maps to the same route in the new build, including numbers used twice', () async {
      final (app, _) = await openA();
      final keysA = {for (final r in await app.db!.routeKeys()) r.id: r};
      final genA = app.generation;
      await app.updateTimetable();
      final keysB = {for (final r in await app.db!.routeKeys()) r.id: r};

      var ambiguous = 0;
      for (final a in keysA.values) {
        final id = app.resolveRouteId(a.id, from: genA);
        if (a.id == droppedRouteId) {
          expect(id, isNull, reason: 'renamed in the new build');
          continue;
        }
        final b = keysB[id]!;
        expect((b.noc, b.shortName), (a.noc, a.shortName));
        final expectedAtcos = {for (final x in a.atcos) x == droppedAtco ? 'GONE$x' : x};
        expect(b.atcos, expectedAtcos, reason: '${a.noc} ${a.shortName} must map to the same stops');
        if (keysA.values.where((o) => o.noc == a.noc && o.shortName == a.shortName).length > 1) ambiguous++;
      }
      expect(ambiguous, greaterThan(0), reason: 'the test data has duplicate route numbers');
      final route = RouteInfo(id: keysA.keys.first, shortName: 'x', noc: 'y');
      expect(app.resolveRoute(route, from: app.generation), same(route));
      app.dispose();
    }, skip: skip);

    test('ids are followed through more than one swap', () async {
      final sync = FakeSync([pathA, pathB, pathA]);
      final app = AppState(sync: sync, retireAfter: Duration.zero);
      await app.updateTimetable();
      final routeA = (await app.db!.searchRoutes('52A')).first.route;
      await app.updateTimetable();
      await app.updateTimetable();
      expect(app.generation, 3);
      expect(app.resolveRouteId(routeA.id, from: 1), routeA.id, reason: 'back to the original numbering');
      app.dispose();
    }, skip: skip);
  });

  group('closing the replaced database', () {
    test('close waits for queries already running, then refuses new ones', () async {
      final db = await TimetableDb.open(pathA!);
      final stop = (await db.stopByAtco(hs4))!;
      final running = db.departures(stop.id, noon, const Duration(hours: 3));
      final closed = db.close();
      expect(db.isClosed, isTrue);
      expect(await running, isNotEmpty);
      await closed;
      await expectLater(db.stopByAtco(hs4), throwsA(isA<TimetableClosedException>()));
    }, skip: skip);

    test('the old database stays usable for a grace period after a swap', () async {
      final (app, _) = await openA(retireAfter: const Duration(milliseconds: 300));
      final old = app.db!;
      await app.updateTimetable();
      expect(app.db, isNot(same(old)));
      expect(old.isClosed, isFalse);
      expect(await old.stopByAtco(hs4), isNotNull);
      await Future<void>.delayed(const Duration(milliseconds: 500));
      expect(old.isClosed, isTrue);
      expect(app.db!.isClosed, isFalse);
      app.dispose();
    }, skip: skip);

    test('a resume while init is still opening the timetable leaves exactly one database open', () async {
      SharedPreferences.setMockInitialValues({});
      FlutterSecureStorage.setMockInitialValues({});
      final opened = <TimetableDb>[];
      final sync = FakeSync([pathB], installed: pathA);
      final app = AppState(
        sync: sync,
        retireAfter: Duration.zero,
        openDb: (path) async {
          final db = await TimetableDb.open(path);
          opened.add(db);
          return db;
        },
      );
      final init = app.init();
      app.onResume(); // the app comes back to the foreground mid-init
      await init;
      while (app.updating) {
        await Future<void>.delayed(const Duration(milliseconds: 10));
      }
      await Future<void>.delayed(const Duration(milliseconds: 50));
      expect(opened, hasLength(2));
      expect(opened.where((d) => !d.isClosed), [same(app.db)]);
      expect(app.generation, 2);
      app.dispose();
    }, skip: skip);
  });

  test('a failed background check with a timetable open is not shown as an error', () async {
    final (app, sync) = await openA();
    sync.failWith = Exception('no signal');
    await app.updateTimetable(background: true);
    expect(app.timetableError, isNull);
    expect(app.timetableState, TimetableState.ready);
    await app.updateTimetable(); // asked for in Settings: shown there
    expect(app.timetableError, contains('no signal'));
    app.dispose();
  }, skip: skip);

  group('open panels follow the swap', () {
    /// Pumps until [found] finds something, letting real database I/O run.
    Future<void> pumpUntil(WidgetTester tester, Finder found) async {
      for (var i = 0; i < 300; i++) {
        await tester.runAsync(() => Future<void>.delayed(const Duration(milliseconds: 20)));
        await tester.pump();
        if (found.evaluate().isNotEmpty) return;
      }
      debugPrint([for (final e in find.byType(Text).evaluate()) (e.widget as Text).data].join(' | '));
      fail('timed out waiting for $found');
    }

    testWidgets('an open stop panel switches to the new database and keeps listing departures', (tester) async {
      late AppState app;
      await tester.runAsync(() async => app = (await openA()).$1);
      final stopA = app.stops.firstWhere((s) => s.atco == hs4);
      final oldDb = app.db!;
      var picked = <RouteInfo>{};
      // Like the map: the panel is rebuilt with the same AppState when it notifies.
      await tester.pumpWidget(MaterialApp(
        home: Scaffold(
          body: ListenableBuilder(
            listenable: app,
            builder: (_, _) => StopSheet(
              app: app,
              stop: stopA, // as held before the swap: an id from the old build
              clock: () => noon,
              onClose: () {},
              onLiveVehicles: (_) {},
              onHighlightRoutes: (r) => picked = r,
            ),
          ),
        ),
      ));
      await pumpUntil(tester, find.byType(ListTile));
      expect(find.textContaining(newBuildMark), findsNothing);

      // Pick the route of the first departure, so the filter must survive the swap.
      await tester.tap(find.byType(ListTile).first);
      await tester.pump();
      expect(picked, hasLength(1));
      final chipName = picked.single.shortName;
      expect(tester.widget<FilterChip>(find.widgetWithText(FilterChip, chipName).first).selected, isTrue);

      await tester.runAsync(() => app.updateTimetable()); // swap; the old database is closed at once
      await tester.pump();
      await pumpUntil(tester, find.textContaining(newBuildMark));
      await tester.runAsync(() => Future<void>.delayed(const Duration(milliseconds: 100)));
      expect(oldDb.isClosed, isTrue);
      expect(find.text('Live times unavailable · showing timetable'), findsNothing);

      // Still the same stop's departures, read with the stop's new id and
      // filtered to the same route under its new id.
      final stopB = app.resolveStop(stopA)!;
      final expected = await tester.runAsync(
          () => app.db!.departures(stopB.id, noon.subtract(const Duration(minutes: 30)), const Duration(hours: 2)));
      final routeB = expected!.firstWhere((d) => d.route.shortName == chipName).route;
      final firstRow = expected.firstWhere((d) => d.route.id == routeB.id && !d.scheduled.isBefore(noon));
      expect(find.text(firstRow.headsign), findsWidgets);
      final chipNow = tester.widget<FilterChip>(find.widgetWithText(FilterChip, chipName).first);
      expect(chipNow.selected, isTrue, reason: 'the picked route stays picked after the swap');

      await tester.pumpWidget(const SizedBox());
      await tester.runAsync(() async => app.dispose());
    }, skip: skip != null);

    /// The map never settles (tiles keep loading), so pump a fixed while.
    Future<void> settle(WidgetTester tester) async {
      for (var i = 0; i < 10; i++) {
        await tester.pump(const Duration(milliseconds: 100));
      }
    }

    Future<AppState> pumpMap(WidgetTester tester, {Set<String> favourites = const {}}) async {
      late AppState app;
      await tester.runAsync(() async {
        SharedPreferences.setMockInitialValues({});
        app = (await openA()).$1;
      });
      app.favourites = favourites;
      // The map's tile cache asks for a directory.
      tester.binding.defaultBinaryMessenger.setMockMethodCallHandler(
          const MethodChannel('plugins.flutter.io/path_provider'), (_) async => tmp.path);
      await tester.pumpWidget(MaterialApp(home: MapScreen(app: app)));
      await tester.pump();
      return app;
    }

    Future<void> openFavourite(WidgetTester tester, String title) async {
      await tester.tap(find.byTooltip('Favourites'));
      await settle(tester);
      await tester.tap(find.text(title));
      await settle(tester);
    }

    Future<void> openRouteFromSearch(WidgetTester tester, String number) async {
      await tester.tap(find.text('Search buses or stops'));
      await settle(tester);
      await tester.enterText(find.byType(TextField), number);
      await pumpUntil(tester, find.text('Routes'));
      await tester.tap(find.widgetWithText(ListTile, 'First').first);
      await pumpUntil(tester, find.byType(RouteSheet));
    }

    Future<void> finish(WidgetTester tester, AppState app) async {
      await tester.pumpWidget(const SizedBox());
      await tester.runAsync(() async => app.dispose());
    }

    testWidgets('map: the open stop is looked up again by its code after a swap', (tester) async {
      final app = await pumpMap(tester, favourites: {hs4});
      final title = app.stops.firstWhere((s) => s.atco == hs4).title;
      await openFavourite(tester, title);
      await pumpUntil(tester, find.byType(StopSheet));
      final before = tester.widget<StopSheet>(find.byType(StopSheet)).stop;

      await tester.runAsync(() => app.updateTimetable());
      await tester.pump();
      final after = tester.widget<StopSheet>(find.byType(StopSheet)).stop;
      expect(after.atco, hs4);
      expect(after.id, isNot(before.id), reason: 'the old id names another stop in the new build');
      expect(after.id, app.resolveStop(before)!.id);
      await finish(tester, app);
    }, skip: skip != null);

    testWidgets('map: a stop that is no longer in the timetable is closed, with a message', (tester) async {
      final app = await pumpMap(tester, favourites: {droppedAtco});
      final title = app.stops.firstWhere((s) => s.atco == droppedAtco).title;
      await openFavourite(tester, title);
      await pumpUntil(tester, find.byType(StopSheet));

      await tester.runAsync(() => app.updateTimetable());
      await tester.pump();
      expect(find.byType(StopSheet), findsNothing);
      expect(find.text('$title is no longer in the timetable'), findsOneWidget);
      await finish(tester, app);
    }, skip: skip != null);

    testWidgets('map: the route on show is re-read from the new timetable', (tester) async {
      final app = await pumpMap(tester);
      await openRouteFromSearch(tester, '52A');
      expect(find.textContaining('To $newBuildMark'), findsNothing);
      final idBefore = tester.widget<RouteSheet>(find.byType(RouteSheet)).variants.first.route.id;

      await tester.runAsync(() => app.updateTimetable());
      await pumpUntil(tester, find.textContaining('To $newBuildMark'));
      final routeAfter = tester.widget<RouteSheet>(find.byType(RouteSheet)).variants.first.route;
      expect((routeAfter.noc, routeAfter.shortName), ('FSYO', '52A'));
      expect(routeAfter.id, isNot(idBefore));
      await finish(tester, app);
    }, skip: skip != null);

    testWidgets('map: a route picked in a search opened before a swap is the right route', (tester) async {
      final app = await pumpMap(tester);
      await tester.tap(find.text('Search buses or stops'));
      await settle(tester);
      await tester.runAsync(() => app.updateTimetable()); // swap while the search page is open
      await tester.enterText(find.byType(TextField), '52A');
      await pumpUntil(tester, find.text('Routes'));
      await tester.tap(find.widgetWithText(ListTile, 'First').first);
      await pumpUntil(tester, find.byType(RouteSheet));
      final route = tester.widget<RouteSheet>(find.byType(RouteSheet)).variants.first.route;
      expect((route.noc, route.shortName), ('FSYO', '52A'));
      final inNewBuild = await tester.runAsync(() => app.db!.searchRoutes('52A'));
      expect(route.id, inNewBuild!.firstWhere((r) => r.route.noc == 'FSYO').route.id);
      await finish(tester, app);
    }, skip: skip != null);

    testWidgets('an open route panel picks up re-read variants and keeps its direction', (tester) async {
      late AppState app;
      late List<RouteVariant> variantsA, variantsB;
      await tester.runAsync(() async {
        app = (await openA()).$1;
        final route = (await app.db!.searchRoutes('52A')).first.route;
        variantsA = await app.db!.routeVariants(route);
        final gen = app.generation;
        await app.updateTimetable();
        variantsB = await app.db!.routeVariants(app.resolveRoute(route, from: gen)!);
      });
      var variants = variantsA;
      late StateSetter setOuter;
      await tester.pumpWidget(MaterialApp(
        home: Scaffold(
          body: StatefulBuilder(builder: (_, setState) {
            setOuter = setState;
            return RouteSheet(app: app, variants: variants, onClose: () {}, onStop: (_) {}, onVehicles: (_) {});
          }),
        ),
      ));
      // Show the second direction, then hand over the re-read route.
      await tester.tap(find.textContaining('To ${variantsA[1].headsign}'));
      await tester.pump();
      setOuter(() => variants = variantsB);
      await tester.pump();
      final shownDir = variantsA[1].direction;
      final iB = variantsB.indexWhere((v) => v.direction == shownDir);
      final seg = tester.widget<SegmentedButton<int>>(find.byType(SegmentedButton<int>));
      expect(seg.selected, {iB});
      expect(find.text(variantsB[iB].stops.first.title), findsWidgets);

      await tester.pumpWidget(const SizedBox());
      await tester.runAsync(() async => app.dispose());
    }, skip: skip != null);
  });
}
