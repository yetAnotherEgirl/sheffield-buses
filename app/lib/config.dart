/// App-wide settings. Values marked SETUP must be filled in once.
library;

/// Where the weekly timetable build is published (the GitHub Release made by
/// .github/workflows/build-timetable.yml). SETUP: replace OWNER/REPO.
const timetableBaseUrl =
    'https://github.com/yetAnotherEgirl/sheffield-buses/releases/download/timetable-latest';

/// Ed25519 public key that signs the timetable (base64, 32 bytes).
/// SETUP: run `python pipeline/sign.py keygen` and paste the public half here.
const timetablePublicKeyB64 = '3CLQz7H4ObB7X9SIP+MUNrde9lb4CvWLpoH1B0GSpV8=';

/// Bus Open Data Service live vehicle locations (SIRI-VM).
const bodsDatafeedUrl = 'https://data.bus-data.dft.gov.uk/api/v1/datafeed/';

/// Operators shown in the app (National Operator Codes).
const operatorNocs = ['FSYO', 'SYRK'];

/// Initial map view: Sheffield city centre.
const initialLat = 53.3811;
const initialLon = -1.4701;

/// How often live positions are fetched while a stop is open.
const livePollInterval = Duration(seconds: 20);

/// Positions older than this are ignored.
const maxPositionAge = Duration(seconds: 120);

/// How far ahead departures are listed.
const departuresWindow = Duration(minutes: 90);

/// OpenStreetMap tiles. The tile usage policy asks for an identifying User-Agent.
const tileUrl = 'https://tile.openstreetmap.org/{z}/{x}/{y}.png';
const tileUserAgentPackage = 'dev.openbus.open_bus';
