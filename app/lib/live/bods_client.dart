import 'dart:isolate';

import 'package:http/http.dart' as http;

import '../config.dart';
import 'siri_vm.dart';

class BodsException implements Exception {
  BodsException(this.message, {this.badKey = false});
  final String message;
  final bool badKey;
  @override
  String toString() => message;
}

/// Fetches live vehicle positions from the Bus Open Data Service.
class BodsClient {
  BodsClient(this.apiKey, {http.Client? client}) : _client = client ?? http.Client();

  final String apiKey;
  final http.Client _client;

  /// Builds the datafeed URL. Kept separate so the parameter format can be
  /// checked in tests: boundingBox is minLon,minLat,maxLon,maxLat.
  static Uri datafeedUri({
    required String apiKey,
    required double south,
    required double west,
    required double north,
    required double east,
    List<String> operators = operatorNocs,
  }) {
    String f(double v) => v.toStringAsFixed(4);
    return Uri.parse(bodsDatafeedUrl).replace(queryParameters: {
      'boundingBox': '${f(west)},${f(south)},${f(east)},${f(north)}',
      'operatorRef': operators.join(','),
      'api_key': apiKey,
    });
  }

  Future<List<VehiclePosition>> vehicles({
    required double south,
    required double west,
    required double north,
    required double east,
  }) async {
    final uri = datafeedUri(apiKey: apiKey, south: south, west: west, north: north, east: east);
    final http.Response res;
    try {
      res = await _client.get(uri).timeout(const Duration(seconds: 15));
    } catch (e) {
      throw BodsException('No connection to the live bus feed');
    }
    if (res.statusCode == 401 || res.statusCode == 403) {
      throw BodsException('Your Bus Open Data API key was rejected', badKey: true);
    }
    if (res.statusCode != 200) {
      throw BodsException('Live bus feed error (${res.statusCode})');
    }
    final body = res.body;
    // Parsing a few hundred vehicles takes long enough to stutter the map.
    return Isolate.run(() => parseSiriVm(body));
  }
}
