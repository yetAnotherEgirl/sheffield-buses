import 'package:flutter_test/flutter_test.dart';
import 'package:latlong2/latlong.dart';
import 'package:open_bus/data/geo.dart';
import 'package:open_bus/data/models.dart';
import 'package:open_bus/live/eta.dart';
import 'package:open_bus/live/siri_vm.dart';

/// A straight east-west route 2 km long with stops every 500 m, 2 minutes apart.
final shape = [for (var i = 0; i <= 20; i++) LatLng(53.38, -1.50 + i * 0.0015)];
final cum = cumulativeMetres(shape);
final geom = TripGeometry(
  shape: shape,
  shapeCum: cum,
  stopDist: [for (var i = 0; i <= 4; i++) cum.last * i / 4],
  arrOffset: [0, 120, 240, 360, 480],
  depOffset: [0, 120, 240, 360, 480],
);

final start = DateTime(2026, 11, 27, 15, 0);

Departure dep({int stopIndex = 3, String? vj = '1043'}) => Departure(
      tripId: 1,
      route: const RouteInfo(id: 1, shortName: '52A', noc: 'FSYO'),
      headsign: 'Loxley',
      scheduled: start.add(Duration(seconds: geom.depOffset[stopIndex])),
      serviceDay: DateTime(2026, 11, 27),
      stopIndex: stopIndex,
      patternId: 1,
      direction: 0,
      tripStart: start,
      vjCode: vj,
      originAtco: '370023697',
    );

VehiclePosition bus(double along, DateTime at, {String line = '52A', String op = 'FSYO', String? code}) =>
    VehiclePosition(
      recordedAt: at,
      position: pointAlong(shape, cum, along),
      operatorRef: op,
      publishedLineName: line,
      journeyCode: code,
      originAimedDeparture: start,
      originRef: '370023697',
    );

void main() {
  test('line and operator must match', () {
    expect(identityMatch(dep(), bus(0, start, line: '52')), isNull);
    expect(identityMatch(dep(), bus(0, start, op: 'SYRK')), isNull);
    expect(identityMatch(dep(), bus(0, start, code: '1043')), MatchKind.journeyCode);
    expect(identityMatch(dep(), bus(0, start)), MatchKind.originTime);
  });

  test('origin time and origin stop must both agree', () {
    final wrongStop = VehiclePosition(
        recordedAt: start, position: shape.first, operatorRef: 'FSYO', publishedLineName: '52A',
        originAimedDeparture: start, originRef: '370099999');
    expect(identityMatch(dep(), wrongStop), isNull);
    final wrongTime = VehiclePosition(
        recordedAt: start, position: shape.first, operatorRef: 'FSYO', publishedLineName: '52A',
        originAimedDeparture: start.add(const Duration(minutes: 5)), originRef: '370023697');
    expect(identityMatch(dep(), wrongTime), isNull);
  });

  test('on-time bus gives scheduled time', () {
    // Bus at stop 1 exactly when due there (2 min after start).
    final now = start.add(const Duration(minutes: 2));
    final r = estimate(dep(), geom, bus(geom.stopDist[1], now), MatchKind.originTime, now);
    final live = (r as EtaLive).estimate;
    expect(live.delay.inSeconds.abs(), lessThan(5));
    expect(live.expected.difference(start.add(const Duration(minutes: 6))).inSeconds.abs(), lessThan(5));
  });

  test('late bus pushes the estimate back by the delay', () {
    // Due at stop 1 at +2 min, actually there at +5 min: 3 minutes late.
    final now = start.add(const Duration(minutes: 5));
    final r = estimate(dep(), geom, bus(geom.stopDist[1], now), MatchKind.originTime, now) as EtaLive;
    expect(r.estimate.delay.inMinutes, 3);
    expect(r.estimate.expected, start.add(const Duration(minutes: 9)));
  });

  test('early bus only counts half the earliness', () {
    // At stop 2 (+4 min) after only 2 minutes: 2 minutes early, estimate 1 minute early.
    final now = start.add(const Duration(minutes: 2));
    final r = estimate(dep(), geom, bus(geom.stopDist[2], now), MatchKind.originTime, now) as EtaLive;
    expect(r.estimate.delay.inMinutes, -2);
    expect(r.estimate.expected, start.add(const Duration(minutes: 5)));
  });

  test('bus past the stop counts as departed', () {
    final now = start.add(const Duration(minutes: 7));
    final r = estimate(dep(), geom, bus(geom.stopDist[3] + 200, now), MatchKind.originTime, now);
    expect(r, isA<EtaDeparted>());
  });

  test('bus off the route is not matched', () {
    final now = start.add(const Duration(minutes: 2));
    final off = VehiclePosition(
        recordedAt: now, position: const LatLng(53.40, -1.48), operatorRef: 'FSYO', publishedLineName: '52A');
    expect(estimate(dep(), geom, off, MatchKind.position, now), isNull);
  });

  test('position-only match rejects a bus wildly out of step', () {
    // A bus at the very start 40 minutes after this trip should have left is another trip.
    final now = start.add(const Duration(minutes: 40));
    expect(estimate(dep(), geom, bus(geom.stopDist[1], now), MatchKind.position, now), isNull);
  });

  test('scheduled offset and position are inverses', () {
    for (final off in [0.0, 60.0, 200.0, 333.0, 480.0]) {
      expect(scheduledOffsetAt(geom, scheduledAlongAt(geom, off)), closeTo(off, 1e-6));
    }
  });

  group('bus still on its previous trip', () {
    final now = start.subtract(const Duration(minutes: 5));
    final v = bus(0, now);
    test('finishing in time leaves the trip on schedule', () {
      final e = chainedEstimate(dep(), v, start.subtract(const Duration(minutes: 3)), now);
      expect(e.expected, dep().scheduled);
      expect(e.delay, Duration.zero);
      expect(e.matchedBy, MatchKind.previousTrip);
    });
    test('finishing late carries the lateness on, after turning round', () {
      final e = chainedEstimate(dep(), v, start.add(const Duration(minutes: 6)), now);
      expect(e.delay, const Duration(minutes: 7));
      expect(e.expected, dep().scheduled.add(const Duration(minutes: 7)));
    });
  });
}
