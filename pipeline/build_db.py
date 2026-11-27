#!/usr/bin/env python3
"""Build the compact timetable database used by the app.

Input:  BODS regional GTFS zip (e.g. yorkshire) + NaPTAN stops CSV.
Output: SQLite database containing only the chosen operators' trips that
        serve at least one stop inside the bounding box.

Trips are stored as (pattern, timing, start_time):
  * a pattern is an ordered list of stops on one shape (few hundred),
  * a timing is a list of arrival/departure offsets from the trip start
    (a few thousand), shared by every trip that runs to the same schedule.
This is ~10x smaller than raw GTFS stop_times.

Usage:
    python build_db.py --gtfs yorkshire.zip --naptan stops.csv --out sheffield.sqlite
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import math
import sqlite3
import struct
import sys
import zipfile
from collections import defaultdict

DEFAULT_NOCS = ("FSYO", "SYRK")
DEFAULT_BBOX = (53.30, -1.62, 53.47, -1.33)  # south, west, north, east
SIMPLIFY_METRES = 4.0
SCHEMA_VERSION = "1"

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE agencies (id INTEGER PRIMARY KEY, noc TEXT NOT NULL, name TEXT NOT NULL);
CREATE TABLE routes (
  id INTEGER PRIMARY KEY, agency_id INTEGER NOT NULL,
  short_name TEXT NOT NULL, long_name TEXT NOT NULL);
CREATE TABLE stops (
  id INTEGER PRIMARY KEY, atco TEXT NOT NULL UNIQUE, naptan_code TEXT,
  name TEXT NOT NULL, indicator TEXT, locality TEXT, bearing TEXT,
  lat REAL NOT NULL, lon REAL NOT NULL,
  in_area INTEGER NOT NULL);          -- 1 if inside the bbox (shown on the map)
CREATE TABLE services (
  id INTEGER PRIMARY KEY,
  days INTEGER NOT NULL,              -- bit0 = Monday ... bit6 = Sunday
  start_date INTEGER NOT NULL, end_date INTEGER NOT NULL);  -- YYYYMMDD
CREATE TABLE service_exceptions (
  service_id INTEGER NOT NULL, date INTEGER NOT NULL,
  type INTEGER NOT NULL,              -- 1 = added, 2 = removed
  PRIMARY KEY (service_id, date)) WITHOUT ROWID;
CREATE TABLE shapes (
  id INTEGER PRIMARY KEY,
  points BLOB NOT NULL);              -- little-endian int32 pairs: lat*1e5, lon*1e5
CREATE TABLE patterns (
  id INTEGER PRIMARY KEY, route_id INTEGER NOT NULL,
  direction INTEGER, shape_id INTEGER);
CREATE TABLE pattern_stops (
  pattern_id INTEGER NOT NULL, idx INTEGER NOT NULL, stop_id INTEGER NOT NULL,
  dist REAL,                          -- metres along the pattern's shape
  pickup INTEGER NOT NULL, dropoff INTEGER NOT NULL,
  PRIMARY KEY (pattern_id, idx)) WITHOUT ROWID;
CREATE TABLE timing_offsets (
  timing_id INTEGER NOT NULL, idx INTEGER NOT NULL,
  arr INTEGER NOT NULL, dep INTEGER NOT NULL,   -- seconds after trip start
  PRIMARY KEY (timing_id, idx)) WITHOUT ROWID;
CREATE TABLE trips (
  id INTEGER PRIMARY KEY, pattern_id INTEGER NOT NULL, timing_id INTEGER NOT NULL,
  service_id INTEGER NOT NULL, headsign TEXT NOT NULL,
  start_time INTEGER NOT NULL,        -- seconds after midnight of the service day
  block INTEGER,                      -- trips worked by the same vehicle share a block
  vj_code TEXT);                      -- TransXChange vehicle journey code
CREATE TABLE route_stops (
  stop_id INTEGER NOT NULL, route_id INTEGER NOT NULL,
  PRIMARY KEY (stop_id, route_id)) WITHOUT ROWID;
"""

INDEXES = """
CREATE INDEX pattern_stops_by_stop ON pattern_stops (stop_id, pattern_id);
CREATE INDEX trips_by_pattern ON trips (pattern_id, start_time);
CREATE INDEX trips_by_vj ON trips (vj_code);
"""


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def read_csv(zf: zipfile.ZipFile, name: str):
    with zf.open(name) as raw:
        yield from csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8-sig", newline=""))


def parse_time(s: str) -> int:
    h, m, sec = s.split(":")
    return int(h) * 3600 + int(m) * 60 + int(sec)


def in_bbox(lat: float, lon: float, bbox) -> bool:
    s, w, n, e = bbox
    return s <= lat <= n and w <= lon <= e


# --- geometry -------------------------------------------------------------

M_PER_DEG = 111_320.0


def to_xy(lat: float, lon: float, lat0: float) -> tuple[float, float]:
    """Equirectangular projection in metres; accurate enough at city scale."""
    return lon * M_PER_DEG * math.cos(math.radians(lat0)), lat * M_PER_DEG


def simplify(points: list[tuple[float, float]], tol: float) -> list[tuple[float, float]]:
    """Douglas-Peucker on (lat, lon) points with a tolerance in metres."""
    if len(points) < 3:
        return points
    lat0 = points[0][0]
    xy = [to_xy(la, lo, lat0) for la, lo in points]
    keep = [False] * len(points)
    keep[0] = keep[-1] = True
    stack = [(0, len(points) - 1)]
    tol2 = tol * tol
    while stack:
        a, b = stack.pop()
        (ax, ay), (bx, by) = xy[a], xy[b]
        dx, dy = bx - ax, by - ay
        seg2 = dx * dx + dy * dy
        best, best_i = -1.0, -1
        for i in range(a + 1, b):
            px, py = xy[i]
            t = 0.0 if seg2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg2))
            d2 = (px - ax - t * dx) ** 2 + (py - ay - t * dy) ** 2
            if d2 > best:
                best, best_i = d2, i
        if best > tol2:
            keep[best_i] = True
            stack.append((a, best_i))
            stack.append((best_i, b))
    return [p for p, k in zip(points, keep) if k]


CANDIDATE_RADIUS = 300.0  # metres; places along the shape a stop could plausibly sit


def _stop_candidates(xy, cum, px: float, py: float) -> list[tuple[float, float]]:
    """(distance along shape, offset from shape) for each pass of the shape near the stop.

    Every local minimum of the offset within CANDIDATE_RADIUS is a candidate,
    so a loop or out-and-back route that passes the stop twice gives two
    candidates, even when the passes are close together near a turnaround.
    If no segment is that close, the single closest point is used.
    """
    segs = []
    for i in range(len(xy) - 1):
        (x1, y1), (x2, y2) = xy[i], xy[i + 1]
        dx, dy = x2 - x1, y2 - y1
        seg2 = dx * dx + dy * dy
        t = 0.0 if seg2 == 0 else max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / seg2))
        segs.append((cum[i] + t * (cum[i + 1] - cum[i]), math.hypot(px - x1 - t * dx, py - y1 - t * dy)))
    cands: list[tuple[float, float]] = []
    for i, (along, off) in enumerate(segs):
        if off > CANDIDATE_RADIUS:
            continue
        if (i > 0 and segs[i - 1][1] < off) or (i + 1 < len(segs) and segs[i + 1][1] < off):
            continue
        if cands and along - cands[-1][0] < 30.0:  # same pass (e.g. stop exactly on a vertex)
            if off < cands[-1][1]:
                cands[-1] = (along, off)
            continue
        cands.append((along, off))
    if not cands:
        return [min(segs, key=lambda s: s[1])]
    if len(cands) > 8:
        cands = sorted(sorted(cands, key=lambda c: c[1])[:8])
    return cands


def project_stops(points: list[tuple[float, float]], stops: list[tuple[float, float]]) -> list[float]:
    """Distance along the shape for each stop, non-decreasing along the trip.

    Picks one candidate per stop so the distances stay in order and the total
    offset from the shape is smallest (dynamic programming). This resolves
    loops and out-and-back routes, where a greedy nearest-point match can lock
    on to the wrong pass and misplace every stop after it.
    """
    lat0 = points[0][0]
    xy = [to_xy(la, lo, lat0) for la, lo in points]
    cum = [0.0]
    for (x1, y1), (x2, y2) in zip(xy, xy[1:]):
        cum.append(cum[-1] + math.hypot(x2 - x1, y2 - y1))
    cands = [_stop_candidates(xy, cum, *to_xy(la, lo, lat0)) for la, lo in stops]

    BACKWARDS_PENALTY = 10_000.0  # allowed only if nothing else fits
    cost = [[off for _, off in cands[0]]]
    back: list[list[int]] = [[-1] * len(cands[0])]
    for i in range(1, len(cands)):
        row_cost, row_back = [], []
        for along, off in cands[i]:
            best, best_j = float("inf"), 0
            for j, (prev_along, _) in enumerate(cands[i - 1]):
                c = cost[i - 1][j] + (0.0 if prev_along <= along + 1.0 else BACKWARDS_PENALTY)
                if c < best:
                    best, best_j = c, j
            row_cost.append(best + off)
            row_back.append(best_j)
        cost.append(row_cost)
        back.append(row_back)

    j = min(range(len(cost[-1])), key=cost[-1].__getitem__)
    picked = []
    for i in range(len(cands) - 1, -1, -1):
        picked.append(cands[i][j][0])
        j = back[i][j]
    picked.reverse()
    out, prev = [], 0.0
    for d in picked:  # clamp tiny reversals (stops a few metres apart on one segment)
        prev = max(prev, d)
        out.append(round(prev, 1))
    return out


# --- build ----------------------------------------------------------------

def build(gtfs_path: str, naptan_path: str | None, out_path: str, nocs, bbox, today: dt.date) -> dict:
    today_i = int(today.strftime("%Y%m%d"))
    zf = zipfile.ZipFile(gtfs_path)

    agencies = {}  # gtfs agency_id -> (id, noc, name)
    for r in read_csv(zf, "agency.txt"):
        if r.get("agency_noc", "").strip() in nocs:
            agencies[r["agency_id"]] = (len(agencies) + 1, r["agency_noc"].strip(), r["agency_name"])
    if not agencies:
        raise SystemExit(f"no agencies found for NOCs {nocs}")
    log(f"agencies: {sorted(a[1] for a in agencies.values())}")

    routes = {}  # gtfs route_id -> (id, agency id, short, long)
    for r in read_csv(zf, "routes.txt"):
        if r["agency_id"] in agencies:
            routes[r["route_id"]] = (len(routes) + 1, agencies[r["agency_id"]][0],
                                     r["route_short_name"], r["route_long_name"])

    cal = {r["service_id"]: r for r in read_csv(zf, "calendar.txt")}
    exc = defaultdict(list)
    for r in read_csv(zf, "calendar_dates.txt"):
        exc[r["service_id"]].append((int(r["date"]), int(r["exception_type"])))

    def service_alive(sid: str) -> bool:
        c = cal.get(sid)
        if c and int(c["end_date"]) >= today_i:
            return True
        return any(d >= today_i and t == 1 for d, t in exc.get(sid, ()))

    cand_trips = {r["trip_id"]: r for r in read_csv(zf, "trips.txt")
                  if r["route_id"] in routes and service_alive(r["service_id"])}
    log(f"routes: {len(routes)}, candidate trips: {len(cand_trips)}")

    gstops = {}
    for r in read_csv(zf, "stops.txt"):
        try:
            gstops[r["stop_id"]] = (r["stop_name"], float(r["stop_lat"]), float(r["stop_lon"]), r.get("stop_code", ""))
        except ValueError:
            continue

    st = defaultdict(list)
    for n, r in enumerate(read_csv(zf, "stop_times.txt"), 1):
        if n % 2_000_000 == 0:
            log(f"  stop_times scanned: {n:,}")
        if r["trip_id"] in cand_trips and r["stop_id"] in gstops:
            st[r["trip_id"]].append((int(r["stop_sequence"]), r["stop_id"], parse_time(r["arrival_time"]),
                                     parse_time(r["departure_time"]), int(r.get("pickup_type") or 0),
                                     int(r.get("drop_off_type") or 0)))
    trips = {}
    for tid, rows in st.items():
        rows.sort()
        if len(rows) >= 2 and any(in_bbox(gstops[s][1], gstops[s][2], bbox) for _, s, *_ in rows):
            trips[tid] = rows
    del st
    log(f"trips in area: {len(trips)}")

    used_shapes = {cand_trips[t]["shape_id"] for t in trips if cand_trips[t].get("shape_id")}
    raw_shapes = defaultdict(list)
    for r in read_csv(zf, "shapes.txt"):
        if r["shape_id"] in used_shapes:
            raw_shapes[r["shape_id"]].append((int(r["shape_pt_sequence"]), float(r["shape_pt_lat"]), float(r["shape_pt_lon"])))

    # simplify + deduplicate shapes
    shape_ids: dict[str, int] = {}       # gtfs shape_id -> our id
    shape_points: dict[int, list] = {}   # our id -> points
    blob_ids: dict[bytes, int] = {}
    for gid in sorted(raw_shapes):
        pts = [(round(la, 5), round(lo, 5)) for _, la, lo in sorted(raw_shapes[gid])]
        pts = [p for i, p in enumerate(pts) if i == 0 or p != pts[i - 1]]
        if len(pts) < 2:
            continue
        pts = simplify(pts, SIMPLIFY_METRES)
        blob = b"".join(struct.pack("<ii", round(la * 1e5), round(lo * 1e5)) for la, lo in pts)
        if blob not in blob_ids:
            blob_ids[blob] = len(blob_ids) + 1
            shape_points[blob_ids[blob]] = pts
        shape_ids[gid] = blob_ids[blob]
    del raw_shapes
    log(f"shapes: {len(shape_ids)} gtfs -> {len(blob_ids)} distinct")

    naptan = {}
    if naptan_path:
        with open(naptan_path, encoding="utf-8-sig", newline="") as f:
            naptan = {r["ATCOCode"]: r for r in csv.DictReader(f)}

    # --- assign ids -------------------------------------------------------
    stop_ids = {atco: i for i, atco in enumerate(sorted({s for rows in trips.values() for _, s, *_ in rows}), 1)}
    service_ids = {gid: i for i, gid in enumerate(sorted({cand_trips[t]["service_id"] for t in trips}), 1)}
    patterns: dict[tuple, int] = {}
    timings: dict[tuple, int] = {}
    blocks: dict[str, int] = {}
    trip_rows = []
    for tid in sorted(trips, key=lambda t: (cand_trips[t]["route_id"], trips[t][0][3])):
        rows, t = trips[tid], cand_trips[tid]
        route_id = routes[t["route_id"]][0]
        direction = int(t["direction_id"]) if t.get("direction_id") not in (None, "") else None
        shape = shape_ids.get(t.get("shape_id") or "")
        pkey = (route_id, direction, shape, tuple((stop_ids[s], pu, do) for _, s, _, _, pu, do in rows))
        pid = patterns.setdefault(pkey, len(patterns) + 1)
        start = rows[0][3]
        tkey = (pid, tuple((a - start, d - start) for _, _, a, d, _, _ in rows))
        tmid = timings.setdefault(tkey, len(timings) + 1)
        blk = blocks.setdefault(t["block_id"], len(blocks) + 1) if t.get("block_id") else None
        trip_rows.append((len(trip_rows) + 1, pid, tmid, service_ids[t["service_id"]],
                          t.get("trip_headsign") or "", start, blk, t.get("vehicle_journey_code") or None))

    # --- write ------------------------------------------------------------
    db = sqlite3.connect(out_path)
    db.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; PRAGMA page_size=4096;")
    db.executescript(SCHEMA)
    db.executemany("INSERT INTO agencies VALUES (?,?,?)", agencies.values())
    db.executemany("INSERT INTO routes VALUES (?,?,?,?)", routes.values())

    stop_rows = []
    for atco, sid in stop_ids.items():
        name, lat, lon, code = gstops[atco]
        nap = naptan.get(atco, {})
        stop_rows.append((sid, atco, nap.get("NaptanCode") or code or None,
                          nap.get("CommonName") or name, nap.get("Indicator") or None,
                          nap.get("LocalityName") or None, nap.get("Bearing") or None,
                          lat, lon, 1 if in_bbox(lat, lon, bbox) else 0))
    db.executemany("INSERT INTO stops VALUES (?,?,?,?,?,?,?,?,?,?)", stop_rows)

    days_cols = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
    for gid, sid in service_ids.items():
        c = cal.get(gid)
        days = sum(1 << i for i, d in enumerate(days_cols) if c and c[d] == "1")
        db.execute("INSERT INTO services VALUES (?,?,?,?)",
                   (sid, days, int(c["start_date"]) if c else 0, int(c["end_date"]) if c else 0))
        db.executemany("INSERT OR REPLACE INTO service_exceptions VALUES (?,?,?)",
                       [(sid, d, ty) for d, ty in exc.get(gid, ()) if d >= today_i - 1])

    db.executemany("INSERT INTO shapes VALUES (?,?)",
                   [(sid, b"".join(struct.pack("<ii", round(la * 1e5), round(lo * 1e5)) for la, lo in pts))
                    for sid, pts in shape_points.items()])

    stop_ll = {sid: (gstops[atco][1], gstops[atco][2]) for atco, sid in stop_ids.items()}
    route_stops = set()
    for (route_id, direction, shape, seq), pid in patterns.items():
        db.execute("INSERT INTO patterns VALUES (?,?,?,?)", (pid, route_id, direction, shape))
        dists = project_stops(shape_points[shape], [stop_ll[s] for s, _, _ in seq]) if shape else [None] * len(seq)
        db.executemany("INSERT INTO pattern_stops VALUES (?,?,?,?,?,?)",
                       [(pid, i, s, d, pu, do) for i, ((s, pu, do), d) in enumerate(zip(seq, dists))])
        route_stops.update((s, route_id) for s, _, _ in seq)
    for (_, offs), tmid in timings.items():
        db.executemany("INSERT INTO timing_offsets VALUES (?,?,?,?)",
                       [(tmid, i, a, d) for i, (a, d) in enumerate(offs)])
    db.executemany("INSERT INTO trips VALUES (?,?,?,?,?,?,?,?)", trip_rows)
    db.executemany("INSERT INTO route_stops VALUES (?,?)", sorted(route_stops))
    db.executescript(INDEXES)

    feed_version = ""
    if "feed_info.txt" in zf.namelist():
        feed_version = next(read_csv(zf, "feed_info.txt"), {}).get("feed_version", "")
    meta = {"version": dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d%H%M"),
            "built_for": today.isoformat(), "feed_version": feed_version,
            "nocs": ",".join(nocs), "bbox": ",".join(map(str, bbox)), "schema": SCHEMA_VERSION}
    db.executemany("INSERT INTO meta VALUES (?,?)", meta.items())
    db.commit()
    db.execute("VACUUM")
    db.close()
    counts = {"stops": len(stop_rows), "trips": len(trip_rows), "patterns": len(patterns),
              "timings": len(timings), "routes": len(routes), "shapes": len(shape_points)}
    log(f"done: {counts}")
    return {**meta, **counts}


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--gtfs", required=True, help="BODS regional GTFS zip")
    p.add_argument("--naptan", help="NaPTAN stops CSV (optional, improves stop names)")
    p.add_argument("--out", required=True)
    p.add_argument("--nocs", default=",".join(DEFAULT_NOCS), help="operator codes, comma separated")
    p.add_argument("--bbox", default=",".join(map(str, DEFAULT_BBOX)), help="south,west,north,east")
    p.add_argument("--today", help="YYYY-MM-DD (default: today)")
    p.add_argument("--meta-out", help="also write the build summary to this JSON file")
    a = p.parse_args(argv)
    today = dt.date.fromisoformat(a.today) if a.today else dt.date.today()
    summary = build(a.gtfs, a.naptan, a.out, tuple(a.nocs.split(",")),
                    tuple(float(x) for x in a.bbox.split(",")), today)
    if a.meta_out:
        with open(a.meta_out, "w") as f:
            json.dump(summary, f, indent=2)


if __name__ == "__main__":
    main()
