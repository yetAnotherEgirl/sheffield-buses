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


# --- BODS calendar corrections ----------------------------------------------
#
# BODS's TransXChange-to-GTFS converter writes the bank-holiday code
# <NewYearsEve/> as 1 December instead of 31 December (seen in the Yorkshire
# feed of 2026-11-27: every First and Stagecoach weekday journey was removed on
# Tue 1 Dec 2026, while 31 Dec got nothing). "Not on NYE" becomes a removal on
# 1 Dec and "runs on NYE" an addition on 1 Dec, but only for timetables whose
# period covers 1 Dec. The Christmas timetables that hold the real NYE journeys
# start later, so their NYE entries are lost entirely.
#
# Both corrections switch on only when the feed shows the bug, so they stop by
# themselves once BODS fixes the converter.

def ymd(d: dt.date) -> int:
    return int(d.strftime("%Y%m%d"))


def shift(day: int, days: int) -> int:
    """YYYYMMDD integer moved by a number of days (real date arithmetic)."""
    return ymd(dt.date(day // 10000, day // 100 % 100, day % 100) + dt.timedelta(days=days))


def isolated_exceptions(exc: dict[str, dict[int, int]], day: int) -> int:
    """Services with an exception on `day` but not the same one a week before or after.

    Real weekly patterns (school days, every-Tuesday removals) repeat a week
    apart; a converter mistake on one date does not.
    """
    before, after = shift(day, -7), shift(day, 7)
    return sum(1 for e in exc.values()
               if (t := e.get(day)) is not None and e.get(before) != t and e.get(after) != t)


def fix_bods_calendar(cal: dict, exc: dict[str, dict[int, int]]) -> tuple[list[tuple], list[str]]:
    """Undo the BODS New Year's Eve date bug in place, on the whole feed's exceptions.

    `cal` maps service_id -> calendar.txt row (date-list services have none);
    `exc` maps service_id -> {YYYYMMDD: exception_type}.
    Returns (changes, notes): changes are (service_id, date, old type, new type),
    with None meaning no exception; notes say what was detected.
    """
    changes: list[tuple] = []
    notes: list[str] = []
    dates = {d for e in exc.values() for d in e}
    if not dates:
        return changes, notes
    feed_end = max([*dates, *(int(c["end_date"]) for c in cal.values())])

    for year in sorted({d // 10000 for d in dates}):
        dec1, dec24, dec31 = year * 10000 + 1201, year * 10000 + 1224, year * 10000 + 1231

        # 1 Dec: far more one-off exceptions than any ordinary day, and not mirrored on 31 Dec.
        if dec1 in dates:
            n1 = isolated_exceptions(exc, dec1)
            typical = sorted(isolated_exceptions(exc, shift(dec1, k)) for k in range(1, 18))[8]
            n31 = isolated_exceptions(exc, dec31)
            fire = n1 >= max(30, 5 * typical) and n31 < n1 / 2
            notes.append(f"{year}-12-01: {n1} one-off exceptions (typical day {typical}, 31 Dec {n31}): "
                         + ("BODS New Year's Eve bug detected, correcting" if fire else "looks normal"))
            if fire:
                week_later = shift(dec1, 7)
                for sid, e in exc.items():
                    t = e.get(dec1)
                    if t is None:
                        continue
                    # Genuine if the service has the same exception a week later or on a neighbouring day.
                    if t in (e.get(week_later), e.get(shift(dec1, -1)), e.get(shift(dec1, 1))):
                        continue
                    if t == 2 and e.get(week_later) == 1 and sid not in cal:
                        e[dec1] = 1  # date-list service: the bogus removal overwrote a real "runs" date
                    else:
                        del e[dec1]
                    changes.append((sid, dec1, t, e.get(dec1)))

        # 31 Dec: First and Stagecoach treat New Year's Eve exactly like Christmas Eve
        # (checked against their TransXChange, Dec 2026), and Christmas Eve converts correctly.
        if dec24 in dates and dec31 <= feed_end:
            n24 = sum(1 for e in exc.values() if dec24 in e)
            n31 = sum(1 for e in exc.values() if dec31 in e)
            fire = n24 >= 50 and n31 < n24 / 2
            notes.append(f"{year}-12-31: {n31} exceptions against {n24} on Christmas Eve: "
                         + ("New Year's Eve missing, copying Christmas Eve" if fire else "looks normal"))
            if fire:
                for sid, e in exc.items():
                    if dec24 in e and dec31 not in e:
                        e[dec31] = e[dec24]
                        changes.append((sid, dec31, None, e[dec31]))
    return changes, notes


# --- superseded timetable versions ------------------------------------------
#
# Operators (First, notably) publish each new timetable version with no end
# date: a term timetable, then Christmas versions from 20 and 27 Dec, then a new
# term timetable from 3 Jan. In TransXChange a newer version of a service
# replaces the older one from its start date (and, if the newer one has an end
# date, the older one resumes after it). BODS instead gives every open-ended
# version its own calendar running 9 months from its start, so all of them run
# at once (in the 2026-11-27 feed, four First timetables on the same route on
# 5 Jan). BODS's 9-month end date is the signature of "no end date given", so
# only those calendars are cut short.
#
# GTFS loses the TransXChange service (file) a journey came from: BODS makes one
# route per line, and identical calendars share one service id across routes and
# operators. So versions are reconstructed per route from calendar start dates,
# with two corrections:
#   * a later start on the same route can belong to a separate, concurrent
#     service (extra school journeys added from some date). Only a version that
#     looks like a replacement cuts the older one (`concurrent()`);
#   * a line can be dropped from its service's next version (First's 20A and its
#     Christmas-only lines 1, 46 and 57 in Dec 2026). Its last version then has
#     no later start on its own route and would run for 9 months; it ends where
#     the operator's other routes from the same version are replaced
#     (`batch_successors()`).
#
# Cut-offs are expressed as blocked periods per (route, service): tuples of
# (first day, last day, weekday mask), FOREVER as the last day of a permanent
# cut-off. `build()` turns them into end dates and removal exceptions.

FOREVER = 99991231
ALL_DAYS = 0b1111111  # bit0 = Monday ... bit6 = Sunday, as in the services table
DAY_COLS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
# A replacement is judged on its first four weeks (or until the route's next version).
COMPARE_DAYS = 28
# Two versions are concurrent services when they share at most this share of journeys...
CONCURRENT_SHARED = 0.1
# ...and, on days both run, the smaller one runs at most this share of the larger one's trips.
CONCURRENT_VOLUME = 0.25
# A line missing from its operator's next version is only ended if that next version comes
# within this many days (a holiday timetable); otherwise it is left running.
BATCH_MAX_DAYS = 56
# ...and if at least this share of the routes in the same version moved to the same next version.
BATCH_AGREEMENT = 0.75
BATCH_MIN_ROUTES = 3

Blocks = tuple  # tuple[tuple[int, int, int], ...]: (first, last, weekday mask)


def to_date(day: int) -> dt.date:
    return dt.date(day // 10000, day // 100 % 100, day % 100)


def months_later(day: int, months: int) -> dt.date:
    d = to_date(day)
    y, m = divmod(d.month - 1 + months, 12)
    y, m = d.year + y, m + 1
    last = (dt.date(y + m // 12, m % 12 + 1, 1) - dt.timedelta(days=1)).day
    return dt.date(y, m, min(d.day, last))


def open_ended(c: dict) -> bool:
    """A calendar whose end BODS filled in as start + 9 months (allowing a few days' slack)."""
    return abs((to_date(int(c["end_date"])) - months_later(int(c["start_date"]), 9)).days) <= 3


def runs_on(c: dict | None, e: dict[int, int], day: int) -> bool:
    """GTFS rule: an exception wins, otherwise the calendar's weekday and date range."""
    t = e.get(day)
    if t is not None:
        return t == 1
    return bool(c) and c[DAY_COLS[to_date(day).weekday()]] == "1" \
        and int(c["start_date"]) <= day <= int(c["end_date"])


def is_blocked(blocks: Blocks, day: int) -> bool:
    return any(lo <= day <= hi and mask >> to_date(day).weekday() & 1 for lo, hi, mask in blocks)


def merge_blocks(*parts: Blocks) -> Blocks:
    return tuple(sorted({b for p in parts for b in p}))


def route_versions(sids: set[str], cal: dict, exc: dict[str, dict[int, int]]) -> dict[int, dict]:
    """A route's versions by start date: {start: {"sids", "open", "end"}}.

    A date-list service (no calendar row) belongs to the latest version that
    started on or before its first listed date (none if it starts earlier).
    "open" means BODS gave the version its 9-month no-end-date signature; "end"
    is the last day of an operator-bounded version.
    """
    versions: dict[int, dict] = {}
    for s in sids:
        if s in cal:
            v = versions.setdefault(int(cal[s]["start_date"]), {"sids": set(), "open": False, "end": 0})
            v["sids"].add(s)
            if open_ended(cal[s]):
                v["open"] = True
            else:
                v["end"] = max(v["end"], int(cal[s]["end_date"]))
    starts = sorted(versions)
    for s in sids:
        if s not in cal:
            listed = [d for d, t in exc.get(s, {}).items() if t == 1]
            own = [v for v in starts if listed and v <= min(listed)]
            if own:
                versions[own[-1]]["sids"].add(s)
    return versions


def concurrent(route: str, old: set[str], new: set[str], first: int, last: int, cal: dict,
               exc: dict[str, dict[int, int]], counts: dict | None, journeys: dict | None) -> bool:
    """True if two versions on a route look like separate services running side by side.

    A replacement repeats some of the older version's journeys or runs a
    comparable number of trips; a concurrent add-on (extra school journeys,
    say) has journeys of its own and runs far fewer trips than the main
    timetable on the days both run. Without positive evidence of an add-on
    the newer version counts as a replacement: a duplicated timetable is
    caught by the look-ahead check, a missing one often is not.
    """
    if counts is None or journeys is None:
        return False
    jo = set().union(*(journeys.get((route, s), set()) for s in old))
    jn = set().union(*(journeys.get((route, s), set()) for s in new))
    if not jo or not jn or len(jo & jn) > CONCURRENT_SHARED * min(len(jo), len(jn)):
        return False
    n_old = n_new = shared = 0
    day = first
    while day <= last:
        a = sum(counts.get((route, s), 0) for s in old if runs_on(cal.get(s), exc.get(s, {}), day))
        b = sum(counts.get((route, s), 0) for s in new if runs_on(cal.get(s), exc.get(s, {}), day))
        if a and b:
            shared += 1
            n_old += a
            n_new += b
        day = shift(day, 1)
    return shared >= 2 and min(n_old, n_new) <= CONCURRENT_VOLUME * max(n_old, n_new)


def batch_successors(cut_at: dict[tuple[str, int], tuple[int | None, bool]],
                     route_operator: dict[str, str]) -> dict[tuple[str, int], int]:
    """Next version of each operator-wide version change, where the operator's routes agree on it.

    `cut_at[(route, start)]` = (start of the version that replaced the route's
    open-ended version `start`, or None; whether the route had an earlier
    version). Returns {(operator, start): next start} for versions that were a
    change (most routes had an earlier version, so not the operator's base
    timetable), are shared by enough routes, most of which were replaced on the
    same day, within BATCH_MAX_DAYS: a holiday timetable.
    """
    peers: dict[tuple[str, int], list] = defaultdict(list)
    for (route, start), info in cut_at.items():
        peers[(route_operator.get(route), start)].append(info)
    out = {}
    for (op, start), infos in peers.items():
        known = [n for n, _ in infos if n is not None]
        if op is None or len(infos) < BATCH_MIN_ROUTES or not known:
            continue
        if sum(1 for _, earlier in infos if earlier) < BATCH_AGREEMENT * len(infos):
            continue
        top = max(set(known), key=known.count)
        if known.count(top) >= BATCH_AGREEMENT * len(infos) \
                and (to_date(top) - to_date(start)).days <= BATCH_MAX_DAYS:
            out[(op, start)] = top
    return out


def version_end_caps(route_services: dict[str, set[str]], cal: dict, exc: dict[str, dict[int, int]],
                     counts: dict | None = None, journeys: dict | None = None,
                     route_operator: dict[str, str] | None = None,
                     notes: list[str] | None = None,
                     route_names: dict[str, str] | None = None) -> dict[tuple[str, str], Blocks]:
    """(route_id, service_id) -> periods that service must not run on that route.

    `route_services` maps each route to the services its trips use; `counts`
    and `journeys` give each (route, service)'s trip count and set of
    (stops, start time) (used to tell add-ons from replacements);
    `route_operator` maps routes to operators (used for lines dropped from
    their service's next version). Only open-ended versions are cut:
      * from a later open-ended replacement onwards, for good;
      * during a later operator-bounded replacement only (it resumes after).
    """
    notes = notes if notes is not None else []
    name = (lambda r: (route_names or {}).get(r, r))
    blocks: dict[tuple[str, str], Blocks] = {}
    cut_at: dict[tuple[str, int], tuple[int | None, bool]] = {}
    orphans = []  # (route, start): the route's last version, open-ended, with nothing after it
    all_versions = {}
    for route, sids in route_services.items():
        versions = all_versions[route] = route_versions(sids, cal, exc)
        starts = sorted(versions)
        for i, start in enumerate(starts):
            if not versions[start]["open"]:
                continue
            got: list[tuple[int, int, int]] = []
            cut_at[(route, start)] = (None, i > 0)
            later = starts[i + 1:]
            for j, w in enumerate(later):
                upto = shift(later[j + 1], -1) if j + 1 < len(later) else FOREVER
                upto = min(upto, shift(w, COMPARE_DAYS - 1))
                if concurrent(route, versions[start]["sids"], versions[w]["sids"], w, upto,
                              cal, exc, counts, journeys):
                    notes.append(f"route {name(route)}: version from {w} runs alongside the one from {start}")
                    continue
                if versions[w]["open"]:
                    got.append((w, FOREVER, ALL_DAYS))
                    cut_at[(route, start)] = (w, i > 0)
                    break
                got.append((w, versions[w]["end"], ALL_DAYS))
            if not later:
                orphans.append((route, start))
            if got:
                _assign(blocks, route, versions[start]["sids"], cal, tuple(got))
    successors = batch_successors(cut_at, route_operator or {})
    for route, start in orphans:
        nxt = successors.get(((route_operator or {}).get(route), start))
        if nxt:
            notes.append(f"route {name(route)}: missing from its operator's version from {nxt}; "
                         f"version from {start} ends {shift(nxt, -1)}")
            _assign(blocks, route, all_versions[route][start]["sids"], cal, ((nxt, FOREVER, ALL_DAYS),))
    return blocks


def _assign(blocks: dict, route: str, sids: set[str], cal: dict, periods: Blocks) -> None:
    for s in sids:
        if s in cal and not open_ended(cal[s]):
            continue  # the operator's own end date stands
        blocks[(route, s)] = merge_blocks(blocks.get((route, s), ()), periods)


def date_list_caps(route_services: dict[str, set[str]], cal: dict, exc: dict[str, dict[int, int]],
                   journeys: dict[tuple[str, str], set]) -> dict[tuple[str, str], Blocks]:
    """Blocked days for date-list services overlapped by a newer date list on the same route.

    Routes that run only on listed dates (school buses) have no calendar
    versions to go by. A newer list takes over from an older one when it
    repeats some of the older one's journeys (`journeys[(route, service)]` =
    set of (stops, start time)) and lists some of the same days. The older list
    then stops running between the newer list's first and last dates, on the
    weekdays the newer list runs; its dates outside that span are kept (a
    short list, such as exam week, does not end the term's list).
    """
    out: dict[tuple[str, str], Blocks] = {}
    for route, sids in route_services.items():
        lists = {s: sorted(d for d, t in exc.get(s, {}).items() if t == 1) for s in sids if s not in cal}
        lists = {s: d for s, d in lists.items() if d}
        for old, old_days in lists.items():
            for new, new_days in lists.items():
                first, last = new_days[0], new_days[-1]
                if first <= old_days[0] or not journeys.get((route, old), set()) & journeys.get((route, new), set()):
                    continue
                if {d for d in old_days if d >= first} & set(new_days):
                    mask = 0
                    for d in new_days:
                        mask |= 1 << to_date(d).weekday()
                    out[(route, old)] = merge_blocks(out.get((route, old), ()), ((first, last, mask),))
    return out


def service_rows(c: dict | None, e: dict[int, int], blocks: Blocks, since: int,
                 protected: set[int]) -> tuple[int, int, dict[int, int]]:
    """(start, end, {date: exception type}) to store for a service with blocked periods.

    A cut-off on every weekday to the end becomes the end date; exceptions on
    blocked days are dropped, and other blocked days the calendar would run on
    become removals. `protected` dates (added by the calendar fix) are kept.
    """
    start, end = (int(c["start_date"]), int(c["end_date"])) if c else (0, 0)
    cut = min((lo for lo, hi, mask in blocks if hi == FOREVER and mask == ALL_DAYS), default=None)
    if c and cut is not None:
        end = min(end, shift(cut, -1))
    rows = {d: ty for d, ty in e.items() if d >= since and (d in protected or not is_blocked(blocks, d))}
    for lo, hi, mask in blocks:
        day = max(lo, start, since)
        while c and day <= min(hi, end):
            if day not in rows and day not in protected and mask >> to_date(day).weekday() & 1 \
                    and runs_on(c, {}, day):
                rows[day] = 2
            day = shift(day, 1)
    return start, end, rows


# --- build ----------------------------------------------------------------

def build(gtfs_path: str, naptan_path: str | None, out_path: str, nocs, bbox, today: dt.date) -> dict:
    # Keep yesterday's service day too: its trips can run past midnight into today.
    since_i = ymd(today - dt.timedelta(days=1))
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
    exc: dict[str, dict[int, int]] = defaultdict(dict)  # last row wins, as before
    for r in read_csv(zf, "calendar_dates.txt"):
        exc[r["service_id"]][int(r["date"])] = int(r["exception_type"])
    # Before anything reads the exceptions or drops past dates.
    cal_changes, cal_notes = fix_bods_calendar(cal, exc)
    for note in cal_notes:
        log(f"calendar check: {note}")

    def service_alive(sid: str) -> bool:
        c = cal.get(sid)
        if c and int(c["end_date"]) >= since_i:
            return True
        return any(d >= since_i and t == 1 for d, t in exc.get(sid, {}).items())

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
    route_services = defaultdict(set)
    for t in cand_trips.values():
        route_services[t["route_id"]].add(t["service_id"])
    journeys = defaultdict(set)  # (route, service) -> {(stops, start time)}
    counts = defaultdict(int)     # (route, service) -> trips in the area
    for tid, rows in trips.items():
        t = cand_trips[tid]
        journeys[(t["route_id"], t["service_id"])].add((tuple(s for _, s, *_ in rows), rows[0][3]))
        counts[(t["route_id"], t["service_id"])] += 1
    version_notes: list[str] = []
    blocked = version_end_caps(route_services, cal, exc, counts, journeys,
                               {r: v[1] for r, v in routes.items()}, version_notes,
                               {r: f"{v[2]} ({r})" for r, v in routes.items()})
    for note in version_notes:
        log(f"  timetable versions: {note}")
    for key, extra in date_list_caps(route_services, cal, exc, journeys).items():
        blocked[key] = merge_blocks(blocked.get(key, ()), extra)
    # Dates the calendar fix added (New Year's Eve copied from Christmas Eve) survive a cut-off:
    # BODS dropped the newer Christmas version's own New Year's Eve, so these are the only ones.
    protected = {(gid, day) for gid, day, _, new in cal_changes if new == 1}

    def service_key(t: dict) -> tuple[str, Blocks]:  # (gtfs service, blocked periods on this route)
        return t["service_id"], blocked.get((t["route_id"], t["service_id"]), ())

    service_ids = {k: i for i, k in enumerate(sorted({service_key(cand_trips[t]) for t in trips}), 1)}
    log(f"superseded timetable versions cut short: {len({r for r, _ in blocked})} routes, "
        f"{sum(1 for _, b in service_ids if b)} services")
    used_gids = {gid for gid, _ in service_ids}
    kind = {1: "runs", 2: "removed", None: "nothing"}
    fixes = defaultdict(int)
    for gid, day, old, new in cal_changes:
        if gid in used_gids and day >= since_i:
            fixes[day] += 1
            log(f"  calendar fix: service {gid} on {day}: {kind[old]} -> {kind[new]}")
    fixes_note = "; ".join(f"{d}: {n} services" for d, n in sorted(fixes.items())) or "none"
    log(f"calendar fixes kept in this build: {fixes_note}")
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
        trip_rows.append((len(trip_rows) + 1, pid, tmid, service_ids[service_key(t)],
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

    for (gid, blocks), sid in service_ids.items():
        c = cal.get(gid)
        days = sum(1 << i for i, d in enumerate(DAY_COLS) if c and c[d] == "1")
        start, end, rows = service_rows(c, exc.get(gid, {}), blocks, since_i,
                                        {d for g, d in protected if g == gid})
        db.execute("INSERT INTO services VALUES (?,?,?,?)", (sid, days, start, end))
        db.executemany("INSERT OR REPLACE INTO service_exceptions VALUES (?,?,?)",
                       [(sid, d, ty) for d, ty in sorted(rows.items())])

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
            "nocs": ",".join(nocs), "bbox": ",".join(map(str, bbox)), "schema": SCHEMA_VERSION,
            "calendar_fixes": fixes_note}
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
