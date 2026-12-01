# Sheffield Buses

An Android app that shows First South Yorkshire and Stagecoach Yorkshire bus stops on one map, with live arrival times for both. It has no backend:

- **Timetable:** a GitHub Action builds a compact, signed SQLite database every week from the Bus Open Data Service (BODS) GTFS and NaPTAN data, and publishes it as a GitHub Release. The app downloads it and checks the signature.
- **Live times:** the app calls the BODS SIRI-VM API directly, using each user's own free API key. It matches buses to timetabled trips and estimates arrival times on the phone.

```
pipeline/   build_db.py (GTFS + NaPTAN -> sqlite), sign.py (Ed25519), tests/
app/        Flutter app (lib/data, lib/live, lib/ui)
.github/workflows/build-timetable.yml
```

## One-time setup

1. **Signing key.** Run `python -m venv .venv && .venv/bin/pip install -r pipeline/requirements.txt`, then `.venv/bin/python pipeline/sign.py keygen`.
   - Put the *private* value in the GitHub repo secret `DB_SIGNING_KEY`.
   - Paste the *public* value into `timetablePublicKeyB64` in `app/lib/config.dart`.
2. **Release URL.** In `app/lib/config.dart`, set `timetableBaseUrl` to `https://github.com/<you>/<repo>/releases/download/timetable-latest`. The repo must be public, so the app can download without logging in.
3. **First build.** Push the repo, then run the "Build timetable" workflow once from the Actions tab.
4. **API key.** Get a free BODS API key at https://data.bus-data.dft.gov.uk and enter it in the app's Settings.

## Development

```fish
# timetable database
.venv/bin/python pipeline/build_db.py --gtfs yorkshire.zip --naptan naptan.csv --out sheffield.sqlite
TIMETABLE_DB=sheffield.sqlite .venv/bin/pytest pipeline/tests
.venv/bin/python pipeline/check_db.py sheffield.sqlite   # problems in the next 6 weeks (empty days, duplicates, missing routes, bank holidays); warnings to the end of the data

# app
cd app
flutter analyze
TIMETABLE_DB=../sheffield.sqlite flutter test
flutter run            # with the phone plugged in (USB debugging on)
flutter build apk --release
```

Download sources:
- GTFS: https://data.bus-data.dft.gov.uk/timetable/download/gtfs-file/yorkshire/
- NaPTAN: https://naptan.api.dft.gov.uk/v1/access-nodes?dataFormat=csv&atcoAreaCodes=370

## Data and licences

Bus data: Bus Open Data Service and NaPTAN, Open Government Licence v3.0. Map tiles: © OpenStreetMap contributors. The standard OSM tile servers are only meant for light use, so a widely shared version of the app should switch to a different tile provider. This app is not affiliated with First or Stagecoach.
