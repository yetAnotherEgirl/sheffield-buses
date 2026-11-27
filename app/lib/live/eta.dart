import '../data/geo.dart';
import '../data/models.dart';
import 'siri_vm.dart';

/// A live estimate for one departure.
class LiveEstimate {
  const LiveEstimate({
    required this.expected,
    required this.delay,
    required this.vehicle,
    required this.along,
    required this.matchedBy,
  });

  /// Estimated departure time from the stop.
  final DateTime expected;

  /// Positive when running late.
  final Duration delay;
  final VehiclePosition vehicle;

  /// Metres along the trip's shape where the vehicle is.
  final double along;
  final MatchKind matchedBy;
}

enum MatchKind { journeyCode, originTime, position }

/// Result of estimating one departure.
sealed class EtaResult {
  const EtaResult();
}

class EtaLive extends EtaResult {
  const EtaLive(this.estimate);
  final LiveEstimate estimate;
}

/// The matched vehicle has already passed the stop.
class EtaDeparted extends EtaResult {
  const EtaDeparted();
}

/// No usable live data: off the route, unmatched, etc.
class EtaUnknown extends EtaResult {
  const EtaUnknown();
}

String normaliseLine(String s) => s.replaceAll(RegExp(r'\s+'), '').toUpperCase();

/// Can [v] be the bus working [d] at all? Operator and route must agree.
bool sameService(Departure d, VehiclePosition v) {
  if (v.operatorRef != null && v.operatorRef != d.route.noc) return false;
  final line = v.lineName;
  return line != null && normaliseLine(line) == normaliseLine(d.route.shortName);
}

/// How strongly [v]'s identifiers say it is working trip [d] (no geometry).
MatchKind? identityMatch(Departure d, VehiclePosition v) {
  if (!sameService(d, v)) return null;
  final code = d.vjCode;
  if (code != null && (code == v.journeyCode || code == v.datedVehicleJourneyRef)) {
    return MatchKind.journeyCode;
  }
  final origin = v.originAimedDeparture;
  if (origin != null) {
    final diff = origin.difference(d.tripStart).inSeconds.abs();
    return diff <= 90 ? MatchKind.originTime : null;
  }
  return MatchKind.position; // same route but nothing more specific to go on
}

/// Scheduled seconds after the trip start at which the bus is due to be
/// [along] metres into the trip (linear between stops; dwell at stops).
double scheduledOffsetAt(TripGeometry g, double along) {
  final d = g.stopDist;
  if (d.isEmpty) return 0;
  if (along <= d.first) return g.depOffset.first.toDouble();
  for (var i = 0; i < d.length - 1; i++) {
    if (along <= d[i + 1]) {
      final span = d[i + 1] - d[i];
      final t = span <= 0 ? 1.0 : (along - d[i]) / span;
      return g.depOffset[i] + t * (g.arrOffset[i + 1] - g.depOffset[i]);
    }
  }
  return g.arrOffset.last.toDouble();
}

/// Inverse of [scheduledOffsetAt]: where the bus is due to be at [offset].
double scheduledAlongAt(TripGeometry g, double offset) {
  final d = g.stopDist;
  if (d.isEmpty) return 0;
  for (var i = 0; i < d.length - 1; i++) {
    if (offset <= g.depOffset[i]) return d[i];
    if (offset <= g.arrOffset[i + 1]) {
      final span = g.arrOffset[i + 1] - g.depOffset[i];
      final t = span <= 0 ? 1.0 : (offset - g.depOffset[i]) / span;
      return d[i] + t * (d[i + 1] - d[i]);
    }
  }
  return d.last;
}

/// Places [v] on trip [d] and estimates when it reaches [d]'s stop.
///
/// Returns null when the vehicle can't be placed on this trip's route, so a
/// position-only match can be rejected.
EtaResult? estimate(Departure d, TripGeometry g, VehiclePosition v, MatchKind kind, DateTime now) {
  final cands = snapCandidates(g.shape, g.shapeCum, v.position, radius: 150);
  if (cands.isEmpty) return null;

  final atRecord = v.recordedAt.toLocal();
  final scheduledNowOffset = atRecord.difference(d.tripStart).inSeconds.toDouble();
  final expectedAlong = scheduledAlongAt(g, scheduledNowOffset);
  // The pass of the route nearest to where the timetable says the bus should be.
  cands.sort((a, b) => (a.along - expectedAlong).abs().compareTo((b.along - expectedAlong).abs()));
  final fix = cands.first;

  final stopAlong = g.stopDist[d.stopIndex];
  if (fix.along > stopAlong + 40) return const EtaDeparted();

  final nearStart = fix.along < (g.stopDist.length > 1 ? g.stopDist[1] : 200) / 2;
  Duration delay;
  if (nearStart && atRecord.isBefore(d.tripStart)) {
    // Waiting at the first stop before departure time: on time.
    delay = Duration.zero;
  } else {
    delay = Duration(seconds: (scheduledNowOffset - scheduledOffsetAt(g, fix.along)).round());
  }

  // A position-only match must look like this trip: not hours out of step.
  if (kind == MatchKind.position &&
      (delay > const Duration(minutes: 30) || delay < const Duration(minutes: -10))) {
    return null;
  }

  // Early buses usually wait at timing points, so only count half the earliness.
  final applied = delay.isNegative ? delay ~/ 2 : delay;
  var expected = d.scheduled.add(applied);
  if (expected.isBefore(now)) expected = now;
  return EtaLive(LiveEstimate(
      expected: expected, delay: delay, vehicle: v, along: fix.along, matchedBy: kind));
}
