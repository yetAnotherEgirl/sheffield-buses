import 'package:latlong2/latlong.dart';
import 'package:xml/xml.dart';

/// One vehicle position from a SIRI-VM feed.
class VehiclePosition {
  const VehiclePosition({
    required this.recordedAt,
    required this.position,
    this.operatorRef,
    this.lineRef,
    this.publishedLineName,
    this.directionRef,
    this.datedVehicleJourneyRef,
    this.journeyCode,
    this.originRef,
    this.destinationRef,
    this.originAimedDeparture,
    this.blockRef,
    this.vehicleRef,
    this.bearing,
  });

  final DateTime recordedAt;
  final LatLng position;
  final String? operatorRef;
  final String? lineRef;
  final String? publishedLineName;
  final String? directionRef;
  final String? datedVehicleJourneyRef;

  /// Extensions/VehicleJourney/Operational/TicketMachine/JourneyCode.
  final String? journeyCode;
  final String? originRef;
  final String? destinationRef;
  final DateTime? originAimedDeparture;
  final String? blockRef;
  final String? vehicleRef;
  final double? bearing;

  /// The route name passengers see ("52A"), falling back to the line ref.
  String? get lineName => publishedLineName ?? lineRef;

  String get key => '${operatorRef ?? ''}/${vehicleRef ?? datedVehicleJourneyRef ?? position}';
}

/// Parses a SIRI-VM document. Elements are matched by local name, so the
/// namespace prefix the producer uses doesn't matter. Activities without a
/// usable position or timestamp are skipped.
List<VehiclePosition> parseSiriVm(String xml) {
  final doc = XmlDocument.parse(xml);
  final out = <VehiclePosition>[];
  for (final act in doc.descendantElements.where((e) => e.localName == 'VehicleActivity')) {
    final mvj = _child(act, 'MonitoredVehicleJourney');
    if (mvj == null) continue;
    final loc = _child(mvj, 'VehicleLocation');
    final lat = double.tryParse(_text(loc, 'Latitude') ?? '');
    final lon = double.tryParse(_text(loc, 'Longitude') ?? '');
    final recorded = DateTime.tryParse(_text(act, 'RecordedAtTime') ?? '');
    if (lat == null || lon == null || recorded == null) continue;
    if (lat.abs() < 1e-6 && lon.abs() < 1e-6) continue; // "0,0" placeholders
    final framed = _child(mvj, 'FramedVehicleJourneyRef');
    final ticket = _path(act, ['Extensions', 'VehicleJourney', 'Operational', 'TicketMachine']);
    out.add(VehiclePosition(
      recordedAt: recorded,
      position: LatLng(lat, lon),
      operatorRef: _text(mvj, 'OperatorRef'),
      lineRef: _text(mvj, 'LineRef'),
      publishedLineName: _text(mvj, 'PublishedLineName'),
      directionRef: _text(mvj, 'DirectionRef'),
      datedVehicleJourneyRef: _text(framed, 'DatedVehicleJourneyRef'),
      journeyCode: _text(ticket, 'JourneyCode'),
      originRef: _text(mvj, 'OriginRef'),
      destinationRef: _text(mvj, 'DestinationRef'),
      originAimedDeparture: DateTime.tryParse(_text(mvj, 'OriginAimedDepartureTime') ?? ''),
      blockRef: _text(mvj, 'BlockRef'),
      vehicleRef: _text(mvj, 'VehicleRef'),
      bearing: double.tryParse(_text(mvj, 'Bearing') ?? ''),
    ));
  }
  return out;
}

XmlElement? _child(XmlElement? e, String name) {
  if (e == null) return null;
  for (final c in e.childElements) {
    if (c.localName == name) return c;
  }
  return null;
}

XmlElement? _path(XmlElement? e, List<String> names) {
  var cur = e;
  for (final n in names) {
    cur = _child(cur, n);
  }
  return cur;
}

String? _text(XmlElement? e, String name) {
  final t = _child(e, name)?.innerText.trim();
  return t == null || t.isEmpty ? null : t;
}
