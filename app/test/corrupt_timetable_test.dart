// A damaged installed timetable must not leave the app stuck, and must be
// downloaded again rather than kept because its manifest still matches.
import 'dart:convert';
import 'dart:io';

import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:open_bus/app_state.dart';
import 'package:open_bus/data/timetable_sync.dart';
import 'package:path/path.dart' as p;
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sqflite_common_ffi/sqflite_ffi.dart';

import 'support/timetable_fixture.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized(); // AppState listens to app lifecycle
  final realDb = Platform.environment['TIMETABLE_DB'];
  late Directory tmp;

  setUpAll(() {
    sqfliteFfiInit();
    databaseFactory = databaseFactoryFfi;
  });

  setUp(() async {
    SharedPreferences.setMockInitialValues({});
    FlutterSecureStorage.setMockInitialValues({});
    tmp = await Directory.systemTemp.createTemp('corrupt_timetable');
  });

  tearDown(() => tmp.delete(recursive: true));

  /// Installs [bytes] as the timetable, with a manifest that "matches" it.
  Future<void> install(List<int> bytes) async {
    await File(p.join(tmp.path, TimetableSync.dbName)).writeAsBytes(bytes);
    await File(p.join(tmp.path, 'manifest.json'))
        .writeAsString(jsonEncode({'sha256': 'abc', 'file': 'sheffield.sqlite.gz', 'size': 1}));
  }

  Future<void> expectStartsAgain(List<int> installed) async {
    await install(installed);
    final requests = <String>[];
    final sync = TimetableSync(
      dir: tmp,
      client: MockClient((req) async {
        requests.add(req.url.pathSegments.last);
        return http.Response('offline', 503);
      }),
    );
    final app = AppState(sync: sync);
    await app.init(); // must not throw, or the app stays on "Downloading timetable…"
    expect(app.timetableState, TimetableState.missing, reason: 'the retry screen, not a hang');
    expect(app.timetableError, isNotNull);
    expect(app.db, isNull);
    expect(await sync.installedPath(), isNull, reason: 'the damaged file is deleted');
    expect(await sync.installedManifest(), isNull, reason: 'so the next check downloads afresh');
    expect(requests, contains('manifest.json'));
    app.dispose();
  }

  test('a file that is not a database: start-up falls back to downloading', () async {
    await expectStartsAgain(utf8.encode('SQLite format 3\u0000 but then garbage ' * 100));
  });

  test('damage the start-up queries do not reach (caught by the integrity check): start-up falls back to downloading',
      () async {
    // Zero the last pages (trips and indexes); stops and meta still read fine,
    // so without the check the app would open it and fail later, at a stop.
    final bytes = await File(realDb!).readAsBytes();
    final from = bytes.length * 95 ~/ 100 ~/ 4096 * 4096;
    bytes.fillRange(from, bytes.length, 0);
    await expectStartsAgain(bytes);
  }, skip: realDb == null ? 'set TIMETABLE_DB to a built database' : null);

  test('if the damaged file cannot be replaced, the app shows the retry screen', () async {
    final bad = File(p.join(tmp.path, 'bad.sqlite'))..writeAsStringSync('garbage' * 1000);
    // The fake sync "keeps" saying the installed file is current.
    final sync = FakeSync([], installed: bad.path);
    final app = AppState(sync: sync);
    await app.init();
    expect(sync.discarded, greaterThan(0));
    expect(app.timetableState, TimetableState.missing);
    expect(app.timetableError, contains('could not be opened'));
    app.dispose();
  });

  test('a damaged download is deleted and the timetable in use is kept', () async {
    final bad = File(p.join(tmp.path, 'bad.sqlite'))..writeAsStringSync('garbage' * 1000);
    final sync = FakeSync([realDb, bad.path]);
    final app = AppState(sync: sync);
    await app.updateTimetable();
    final good = app.db!;
    await app.updateTimetable(background: true);
    expect(app.db, same(good));
    expect(good.isClosed, isFalse);
    expect(app.timetableState, TimetableState.ready);
    expect(sync.discarded, 1, reason: 'or the next check would find the manifest current and keep it');
    app.dispose();
  }, skip: realDb == null ? 'set TIMETABLE_DB to a built database' : null);
}
