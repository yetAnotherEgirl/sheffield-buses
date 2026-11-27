import 'package:latlong2/latlong.dart';

class Stop {
  const Stop({
    required this.id,
    required this.atco,
    required this.name,
    required this.lat,
    required this.lon,
    this.indicator,
    this.locality,
    this.bearing,
  });

  final int id;
  final String atco;
  final String name;
  final String? indicator;
  final String? locality;
  final String? bearing;
  final double lat;
  final double lon;

  LatLng get point => LatLng(lat, lon);

  /// "Church Street/High Street (HS4)" style label.
  String get title =>
      indicator == null || name.contains(indicator!) ? name : '$name ($indicator)';

  factory Stop.fromRow(Map<String, Object?> r) => Stop(
        id: r['id'] as int,
        atco: r['atco'] as String,
        name: r['name'] as String,
        indicator: r['indicator'] as String?,
        locality: r['locality'] as String?,
        bearing: r['bearing'] as String?,
        lat: (r['lat'] as num).toDouble(),
        lon: (r['lon'] as num).toDouble(),
      );
}

class RouteInfo {
  const RouteInfo({required this.id, required this.shortName, required this.noc});

  final int id;
  final String shortName;
  final String noc;

  @override
  bool operator ==(Object other) => other is RouteInfo && other.id == id;

  @override
  int get hashCode => id.hashCode;
}

/// A route plus its most common destinations, for search results.
class RouteSummary {
  const RouteSummary(this.route, this.headsigns);
  final RouteInfo route;
  final List<String> headsigns;
}

/// One direction of a route: its stops in order and the line it follows.
class RouteVariant {
  const RouteVariant({
    required this.route,
    required this.direction,
    required this.headsign,
    required this.stops,
    required this.shape,
  });

  final RouteInfo route;
  final int? direction;
  final String headsign;
  final List<Stop> stops;
  final List<LatLng> shape;
}

/// One scheduled call of a trip at a stop.
class Departure {
  const Departure({
    required this.tripId,
    required this.route,
    required this.headsign,
    required this.scheduled,
    required this.serviceDay,
    required this.stopIndex,
    required this.patternId,
    required this.direction,
    required this.tripStart,
    this.vjCode,
    this.block,
    this.originAtco,
  });

  final int tripId;
  final RouteInfo route;
  final String headsign;
  final DateTime scheduled;

  /// Local midnight of the service day the trip belongs to.
  final DateTime serviceDay;

  /// Index of the stop within the trip's pattern.
  final int stopIndex;
  final int patternId;
  final int? direction;

  /// Scheduled start of the trip at its first stop.
  final DateTime tripStart;
  final String? vjCode;
  final int? block;

  /// Stop code where the trip starts; live feeds report it as OriginRef.
  final String? originAtco;
}

/// Everything needed to place a vehicle along a trip and estimate arrivals.
class TripGeometry {
  const TripGeometry({
    required this.shape,
    required this.shapeCum,
    required this.stopDist,
    required this.depOffset,
    required this.arrOffset,
  });

  /// Shape points and cumulative metres along them.
  final List<LatLng> shape;
  final List<double> shapeCum;

  /// Per pattern stop: metres along the shape, and scheduled offsets (seconds
  /// after the trip start).
  final List<double> stopDist;
  final List<int> depOffset;
  final List<int> arrOffset;

  double get length => shapeCum.isEmpty ? 0 : shapeCum.last;
}
