import 'dart:convert';
import 'dart:io';
import 'dart:isolate';
import 'dart:typed_data';

import 'package:cryptography/cryptography.dart';
import 'package:http/http.dart' as http;
import 'package:path/path.dart' as p;
import 'package:path_provider/path_provider.dart';

import '../config.dart';

class TimetableSyncException implements Exception {
  TimetableSyncException(this.message);
  final String message;
  @override
  String toString() => message;
}

/// Downloads the signed timetable database from the GitHub Release and keeps
/// it in app storage. A download is only accepted if the manifest and the
/// file are both signed by [timetablePublicKeyB64] and the SHA-256 matches;
/// otherwise the existing database is kept.
class TimetableSync {
  TimetableSync({http.Client? client, Directory? dir})
      : _client = client ?? http.Client(),
        _dirOverride = dir;

  final http.Client _client;
  final Directory? _dirOverride;

  static const dbName = 'sheffield.sqlite';
  static const _manifestName = 'manifest.json';

  Future<Directory> _dir() async {
    final d = _dirOverride ?? Directory(p.join((await getApplicationSupportDirectory()).path, 'timetable'));
    await d.create(recursive: true);
    return d;
  }

  /// Path of the installed database, or null if none has been downloaded yet.
  Future<String?> installedPath() async {
    final f = File(p.join((await _dir()).path, dbName));
    return await f.exists() ? f.path : null;
  }

  Future<Map<String, dynamic>?> installedManifest() async {
    final f = File(p.join((await _dir()).path, _manifestName));
    if (!await f.exists()) return null;
    return jsonDecode(await f.readAsString()) as Map<String, dynamic>;
  }

  /// Deletes the installed database and its manifest, so the next [update]
  /// downloads the timetable again instead of trusting a file that turned out
  /// to be unusable. The manifest goes first: if this is interrupted, the
  /// next update still sees no matching manifest and downloads.
  Future<void> discardInstalled() async {
    final dir = await _dir();
    for (final name in [_manifestName, dbName, '$dbName-journal', '$dbName-wal', '$dbName-shm', '$dbName.tmp']) {
      final f = File(p.join(dir.path, name));
      if (await f.exists()) await f.delete();
    }
  }

  /// Checks for a newer timetable and installs it. Returns the new database
  /// path if one was installed, or null if the installed one is current.
  Future<String?> update() async {
    if (timetablePublicKeyB64.isEmpty || timetableBaseUrl.contains('OWNER/REPO')) {
      throw TimetableSyncException(
          'Timetable source not configured: set timetableBaseUrl and timetablePublicKeyB64 in lib/config.dart.');
    }
    final publicKey = SimplePublicKey(base64Decode(timetablePublicKeyB64), type: KeyPairType.ed25519);

    final manifestBytes = await _get('$timetableBaseUrl/$_manifestName');
    final manifestSig = await _get('$timetableBaseUrl/$_manifestName.sig');
    if (!await _verify(manifestBytes, manifestSig, publicKey)) {
      throw TimetableSyncException('Timetable manifest signature is invalid; keeping the current timetable.');
    }
    final manifest = jsonDecode(utf8.decode(manifestBytes)) as Map<String, dynamic>;
    final current = await installedManifest();
    final dir = await _dir();
    if (current != null &&
        current['sha256'] == manifest['sha256'] &&
        await File(p.join(dir.path, dbName)).exists()) {
      return null;
    }

    final fileName = manifest['file'] as String;
    if (fileName.contains('/') || fileName.contains('..')) {
      throw TimetableSyncException('Unexpected file name in manifest.');
    }
    final gz = await _get('$timetableBaseUrl/$fileName');
    final gzSig = await _get('$timetableBaseUrl/$fileName.sig');
    final sha = await Sha256().hash(gz);
    if (_hex(sha.bytes) != manifest['sha256'] || gz.length != manifest['size']) {
      throw TimetableSyncException('Downloaded timetable does not match its manifest; keeping the current one.');
    }
    if (!await _verify(gz, gzSig, publicKey)) {
      throw TimetableSyncException('Timetable signature is invalid; keeping the current one.');
    }

    final sqlite = await Isolate.run(() => Uint8List.fromList(gzip.decode(gz)));
    if (sqlite.length < 16 || utf8.decode(sqlite.sublist(0, 15), allowMalformed: true) != 'SQLite format 3') {
      throw TimetableSyncException('Downloaded timetable is not a database.');
    }
    // Write a new file and rename it over the old one, so a crash mid-write
    // never leaves a half-written database. An already-open connection keeps
    // reading the old file until it is closed.
    final tmp = File(p.join(dir.path, '$dbName.tmp'));
    await tmp.writeAsBytes(sqlite, flush: true);
    final installed = await tmp.rename(p.join(dir.path, dbName));
    await File(p.join(dir.path, _manifestName)).writeAsBytes(manifestBytes, flush: true);
    return installed.path;
  }

  Future<Uint8List> _get(String url) async {
    final res = await _client.get(Uri.parse(url));
    if (res.statusCode != 200) {
      throw TimetableSyncException('Download failed (${res.statusCode}) for ${Uri.parse(url).pathSegments.last}');
    }
    return res.bodyBytes;
  }

  static Future<bool> _verify(Uint8List data, Uint8List sig, SimplePublicKey key) {
    // Pure-Dart Ed25519 hashes the whole message; keep it off the UI thread.
    final keyBytes = key.bytes;
    return Isolate.run(() => Ed25519().verify(data,
        signature: Signature(sig, publicKey: SimplePublicKey(keyBytes, type: KeyPairType.ed25519))));
  }

  static String _hex(List<int> bytes) => bytes.map((b) => b.toRadixString(16).padLeft(2, '0')).join();
}
