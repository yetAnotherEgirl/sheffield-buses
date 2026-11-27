import 'package:flutter_test/flutter_test.dart';
import 'package:open_bus/live/bods_client.dart';
import 'package:open_bus/live/siri_vm.dart';

// Shaped like a BODS SIRI-VM response. Replace with a captured real sample in Phase 0.
const sample = '''<?xml version="1.0" encoding="UTF-8"?>
<Siri xmlns="http://www.siri.org.uk/siri" version="2.0">
  <ServiceDelivery>
    <ResponseTimestamp>2026-11-27T15:00:05+00:00</ResponseTimestamp>
    <VehicleMonitoringDelivery>
      <VehicleActivity>
        <RecordedAtTime>2026-11-27T15:00:00+00:00</RecordedAtTime>
        <ValidUntilTime>2026-11-27T15:05:00+00:00</ValidUntilTime>
        <MonitoredVehicleJourney>
          <LineRef>52A</LineRef>
          <DirectionRef>outbound</DirectionRef>
          <FramedVehicleJourneyRef>
            <DataFrameRef>2026-11-27</DataFrameRef>
            <DatedVehicleJourneyRef>1043</DatedVehicleJourneyRef>
          </FramedVehicleJourneyRef>
          <PublishedLineName>52A</PublishedLineName>
          <OperatorRef>FSYO</OperatorRef>
          <OriginRef>370023697</OriginRef>
          <DestinationRef>370055500</DestinationRef>
          <OriginAimedDepartureTime>2026-11-27T14:50:00+00:00</OriginAimedDepartureTime>
          <VehicleLocation><Longitude>-1.4690</Longitude><Latitude>53.3830</Latitude></VehicleLocation>
          <Bearing>270.0</Bearing>
          <BlockRef>5201</BlockRef>
          <VehicleRef>63201</VehicleRef>
        </MonitoredVehicleJourney>
        <Extensions>
          <VehicleJourney>
            <Operational><TicketMachine><JourneyCode>1043</JourneyCode></TicketMachine></Operational>
          </VehicleJourney>
        </Extensions>
      </VehicleActivity>
      <VehicleActivity>
        <RecordedAtTime>2026-11-27T15:00:01+00:00</RecordedAtTime>
        <MonitoredVehicleJourney>
          <LineRef>52</LineRef>
          <OperatorRef>SYRK</OperatorRef>
          <VehicleLocation><Longitude>0</Longitude><Latitude>0</Latitude></VehicleLocation>
        </MonitoredVehicleJourney>
      </VehicleActivity>
    </VehicleMonitoringDelivery>
  </ServiceDelivery>
</Siri>''';

void main() {
  test('parses vehicle activities and skips 0,0 positions', () {
    final v = parseSiriVm(sample);
    expect(v, hasLength(1));
    final bus = v.single;
    expect(bus.operatorRef, 'FSYO');
    expect(bus.lineName, '52A');
    expect(bus.datedVehicleJourneyRef, '1043');
    expect(bus.journeyCode, '1043');
    expect(bus.blockRef, '5201');
    expect(bus.vehicleRef, '63201');
    expect(bus.position.latitude, closeTo(53.383, 1e-9));
    expect(bus.position.longitude, closeTo(-1.469, 1e-9));
    expect(bus.originAimedDeparture, DateTime.utc(2026, 11, 27, 14, 50));
    expect(bus.recordedAt, DateTime.utc(2026, 11, 27, 15));
  });

  test('datafeed URL puts the bounding box in lon,lat order', () {
    final uri = BodsClient.datafeedUri(apiKey: 'k', south: 53.3, west: -1.6, north: 53.5, east: -1.3);
    expect(uri.queryParameters['boundingBox'], '-1.6000,53.3000,-1.3000,53.5000');
    expect(uri.queryParameters['operatorRef'], 'FSYO,SYRK');
    expect(uri.queryParameters['api_key'], 'k');
  });
}
