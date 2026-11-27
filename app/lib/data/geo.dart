import 'dart:math' as math;

import 'package:latlong2/latlong.dart';

const _mPerDeg = 111320.0;

/// Local flat projection in metres around [lat0]; accurate at city scale and
/// must match pipeline/build_db.py so distances along shapes agree.
({double x, double y}) toXy(LatLng p, double lat0) =>
    (x: p.longitude * _mPerDeg * math.cos(lat0 * math.pi / 180), y: p.latitude * _mPerDeg);

double metresBetween(LatLng a, LatLng b) {
  final pa = toXy(a, a.latitude), pb = toXy(b, a.latitude);
  return math.sqrt(math.pow(pa.x - pb.x, 2) + math.pow(pa.y - pb.y, 2));
}

List<double> cumulativeMetres(List<LatLng> shape) {
  if (shape.isEmpty) return const [];
  final lat0 = shape.first.latitude;
  final xy = shape.map((p) => toXy(p, lat0)).toList();
  final cum = <double>[0];
  for (var i = 1; i < xy.length; i++) {
    cum.add(cum.last + math.sqrt(math.pow(xy[i].x - xy[i - 1].x, 2) + math.pow(xy[i].y - xy[i - 1].y, 2)));
  }
  return cum;
}

/// A position snapped onto a shape.
class ShapeFix {
  const ShapeFix(this.along, this.offset);

  /// Metres along the shape.
  final double along;

  /// Metres between the real position and the shape.
  final double offset;
}

/// Every place along [shape] where [p] is within [radius] metres (one per pass
/// of the route), closest point of each pass.
List<ShapeFix> snapCandidates(List<LatLng> shape, List<double> cum, LatLng p,
    {double radius = 150}) {
  if (shape.length < 2) return const [];
  final lat0 = shape.first.latitude;
  final q = toXy(p, lat0);
  final segs = <ShapeFix>[];
  var a = toXy(shape[0], lat0);
  for (var i = 0; i < shape.length - 1; i++) {
    final b = toXy(shape[i + 1], lat0);
    final dx = b.x - a.x, dy = b.y - a.y;
    final seg2 = dx * dx + dy * dy;
    final t = seg2 == 0 ? 0.0 : (((q.x - a.x) * dx + (q.y - a.y) * dy) / seg2).clamp(0.0, 1.0);
    final ox = q.x - a.x - t * dx, oy = q.y - a.y - t * dy;
    segs.add(ShapeFix(cum[i] + t * (cum[i + 1] - cum[i]), math.sqrt(ox * ox + oy * oy)));
    a = b;
  }
  final out = <ShapeFix>[];
  for (var i = 0; i < segs.length; i++) {
    final s = segs[i];
    if (s.offset > radius) continue;
    if (i > 0 && segs[i - 1].offset < s.offset) continue;
    if (i + 1 < segs.length && segs[i + 1].offset < s.offset) continue;
    if (out.isNotEmpty && s.along - out.last.along < 30) {
      if (s.offset < out.last.offset) out[out.length - 1] = s;
      continue;
    }
    out.add(s);
  }
  return out;
}

/// The point [along] metres along [shape].
LatLng pointAlong(List<LatLng> shape, List<double> cum, double along) {
  if (shape.isEmpty) throw ArgumentError('empty shape');
  if (along <= 0) return shape.first;
  for (var i = 1; i < cum.length; i++) {
    if (cum[i] >= along) {
      final span = cum[i] - cum[i - 1];
      final t = span == 0 ? 0.0 : (along - cum[i - 1]) / span;
      return LatLng(shape[i - 1].latitude + t * (shape[i].latitude - shape[i - 1].latitude),
          shape[i - 1].longitude + t * (shape[i].longitude - shape[i - 1].longitude));
    }
  }
  return shape.last;
}
