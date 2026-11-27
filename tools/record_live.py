#!/usr/bin/env python3
"""Record the BODS live bus feed for Sheffield, for measuring prediction accuracy.

Saves every response (gzipped SIRI-VM XML) plus the timetable database that
was current at the start, so a recording can be replayed and scored later:

    recordings/2026-11-28_0800/
        timetable.sqlite          timetable the app was using
        snapshots/080000.xml.gz   one file per poll
        log.txt

API key: set BODS_API_KEY, or put the key on its own in
~/.config/open-bus/bods_key (chmod 600). It is never written to the recording.

While it runs, a live map of the buses is drawn in the terminal
(--no-map for plain status lines instead).

Usage:
    python3 tools/record_live.py                # until Ctrl-C
    python3 tools/record_live.py --hours 3      # stop after 3 hours
    python3 tools/record_live.py --until 03:00  # stop at the next 03:00

To record every day on a Raspberry Pi, see tools/pi/README.md.
Exits with status 3 if the API key is rejected (so a service doesn't retry).
"""
from __future__ import annotations

import argparse
import atexit
import datetime as dt
import gzip
import hashlib
import json
import os
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

from live_map import LiveMap

FEED = "https://data.bus-data.dft.gov.uk/api/v1/datafeed/"
BBOX = "-1.62,53.30,-1.33,53.47"  # minLon,minLat,maxLon,maxLat (same area as the app)
OPERATORS = "FSYO,SYRK"
RELEASE = "https://github.com/yetAnotherEgirl/sheffield-buses/releases/download/timetable-latest"
KEY_FILE = Path.home() / ".config" / "open-bus" / "bods_key"
USER_AGENT = "open-bus-recorder/1.0"

stopping = False
resized = False
quiet = False  # True while the map owns the screen; messages then go to the log only
last_note = ""


def log(msg: str, logfile) -> None:
    global last_note
    line = f"{dt.datetime.now():%H:%M:%S} {msg}"
    if quiet:
        last_note = line
    else:
        print(line, flush=True)
    logfile.write(line + "\n")
    logfile.flush()


SIRI = "{http://www.siri.org.uk/siri}"


def fresh_buses(xml: bytes, max_age: float = 120):
    """(lat, lon, operator, bearing) for buses that reported in the last [max_age] seconds."""
    root = ET.fromstring(xml)
    stamp = root.findtext(f".//{SIRI}ResponseTimestamp")
    now = dt.datetime.fromisoformat(stamp) if stamp else dt.datetime.now(dt.timezone.utc)
    out = []
    for act in root.iter(f"{SIRI}VehicleActivity"):
        try:
            rec = dt.datetime.fromisoformat(act.findtext(f"{SIRI}RecordedAtTime"))
            if (now - rec).total_seconds() > max_age:
                continue
            mvj = act.find(f"{SIRI}MonitoredVehicleJourney")
            loc = mvj.find(f"{SIRI}VehicleLocation")
            lat = float(loc.findtext(f"{SIRI}Latitude"))
            lon = float(loc.findtext(f"{SIRI}Longitude"))
            bearing = mvj.findtext(f"{SIRI}Bearing")
            out.append((lat, lon, mvj.findtext(f"{SIRI}OperatorRef") or "", float(bearing) if bearing else None))
        except (AttributeError, TypeError, ValueError):
            continue
    return out


def api_key() -> str:
    key = os.environ.get("BODS_API_KEY", "").strip()
    if not key and KEY_FILE.exists():
        key = KEY_FILE.read_text().strip()
    if not key:
        sys.exit(f"No API key: set BODS_API_KEY or put it in {KEY_FILE}")
    return key


def fetch(url: str, timeout: float = 30) -> tuple[bytes, bool]:
    """Returns (body, body_is_gzipped)."""
    req = urllib.request.Request(url, headers={"Accept-Encoding": "gzip", "User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return res.read(), res.headers.get("Content-Encoding", "").lower() == "gzip"


def download_timetable(dest: Path, logfile) -> None:
    manifest = json.loads(fetch(f"{RELEASE}/manifest.json")[0])
    body, _ = fetch(f"{RELEASE}/{manifest['file']}", timeout=120)
    if hashlib.sha256(body).hexdigest() != manifest["sha256"]:
        raise RuntimeError("timetable checksum mismatch")
    dest.write_bytes(gzip.decompress(body))
    log(f"timetable built for {manifest.get('built_for')} saved ({dest.stat().st_size // 1024} KB)", logfile)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--hours", type=float, help="stop after this many hours (default: run until Ctrl-C)")
    p.add_argument("--until", help="stop at the next HH:MM (local time)")
    p.add_argument("--interval", type=float, default=15, help="seconds between polls (default 15)")
    p.add_argument("--out", type=Path, default=Path(__file__).resolve().parents[1] / "recordings")
    p.add_argument("--no-map", action="store_true", help="print status lines instead of drawing the map")
    a = p.parse_args()
    global quiet, resized

    key = api_key()
    url = FEED + "?" + urllib.parse.urlencode({"boundingBox": BBOX, "operatorRef": OPERATORS, "api_key": key})

    session = a.out / dt.datetime.now().strftime("%Y-%m-%d_%H%M")
    snaps = session / "snapshots"
    snaps.mkdir(parents=True, exist_ok=True)
    logfile = open(session / "log.txt", "a")
    log(f"recording to {session}", logfile)
    timetable = session / "timetable.sqlite"
    last_timetable_try = time.monotonic()

    def get_timetable() -> None:
        try:
            download_timetable(timetable, logfile)
        except Exception as e:  # recording is still useful; retried every few minutes
            log(f"WARNING: could not download timetable ({e}); will retry", logfile)

    get_timetable()

    def stop(*_):
        global stopping
        stopping = True

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)  # terminal window closed

    live_map = None
    if sys.stdout.isatty() and not a.no_map:
        live_map = LiveMap(session / "timetable.sqlite")

        def on_resize(*_):
            global resized
            resized = True

        signal.signal(signal.SIGWINCH, on_resize)
        live_map.start()
        atexit.register(live_map.stop)  # always give the terminal back, even after a crash
        quiet = True
    started = time.monotonic()
    frame = None  # last thing drawn, for redrawing after a resize

    def status_line() -> str:
        mins = int((time.monotonic() - started) // 60)
        left = f", {max(0, int((end - time.monotonic()) // 60))} min left" if end else ""
        return (f"{dt.datetime.now():%H:%M:%S}  recording {mins} min{left}  ·  {polls} polls  ·  "
                f"{total_bytes / 1e6:.1f} MB  ·  {errors} errors  ·  Ctrl-C to stop")

    end = time.monotonic() + a.hours * 3600 if a.hours else None
    if a.until:
        hh, mm = (int(x) for x in a.until.split(":"))
        now = dt.datetime.now()
        stop_at = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if stop_at <= now:
            stop_at += dt.timedelta(days=1)
        until_end = time.monotonic() + (stop_at - now).total_seconds()
        end = min(end, until_end) if end else until_end
        log(f"will stop at {stop_at:%Y-%m-%d %H:%M}", logfile)
    key_rejected = False
    polls = errors = total_bytes = 0
    backoff = a.interval
    next_poll = time.monotonic()
    while not stopping and (end is None or time.monotonic() < end):
        now = dt.datetime.now()
        if not timetable.exists() and time.monotonic() - last_timetable_try > 300:
            last_timetable_try = time.monotonic()  # e.g. no network yet at boot
            get_timetable()
        try:
            body, gz = fetch(url)
            data = body if gz else gzip.compress(body)
            (snaps / f"{now:%H%M%S}.xml.gz").write_bytes(data)
            polls += 1
            total_bytes += len(data)
            backoff = a.interval
            if live_map:
                try:
                    frame = fresh_buses(gzip.decompress(data))
                except ET.ParseError:
                    frame = frame or []
                live_map.draw(frame, status_line(), last_note)
            elif polls % 20 == 1:  # every ~5 minutes
                n = gzip.decompress(data).count(b"<VehicleActivity>")
                log(f"poll {polls}: {n} vehicles, {total_bytes / 1e6:.1f} MB so far, {errors} errors", logfile)
        except urllib.error.HTTPError as e:
            errors += 1
            if e.code in (401, 403):
                log("API key rejected (HTTP %d); stopping" % e.code, logfile)
                key_rejected = True
                break
            log(f"HTTP {e.code}; retrying", logfile)
            backoff = min(backoff * 2, 300)
        except Exception as e:  # network blips: keep going
            errors += 1
            log(f"error: {e.__class__.__name__}: {str(e).replace(key, '***')}; retrying", logfile)
            backoff = min(backoff * 2, 300)
        next_poll += backoff  # the normal interval, or longer after errors
        delay = next_poll - time.monotonic()
        if delay < 0:  # fell behind (sleep/suspend): resync rather than burst
            next_poll = time.monotonic()
            delay = 0
        while delay > 0 and not stopping:
            time.sleep(min(delay, 1))
            delay = next_poll - time.monotonic()
            if live_map and frame is not None:  # keep the clock ticking; redraw after resize
                if resized:
                    resized = False
                    sys.stdout.write("\x1b[2J")
                live_map.draw(frame, status_line(), last_note)

    if live_map:
        live_map.stop()
        quiet = False
    log(f"stopped after {polls} polls ({total_bytes / 1e6:.1f} MB, {errors} errors)", logfile)
    logfile.close()
    if key_rejected:
        sys.exit(3)


if __name__ == "__main__":
    main()
