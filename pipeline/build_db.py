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
from collections import Counter, defaultdict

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
# BODS's TransXChange (TXC) to GTFS converter gets some bank-holiday codes wrong.
# Each fault below was confirmed by comparing operators' TXC with the Yorkshire
# GTFS feed of 2026-11-27. The converter's source isn't public, so the
# mechanisms are inferred from input and output, and every correction switches
# itself on only when the feed shows the fault, so it stops once BODS fixes it.
#
# 1. <NewYearsEve/> becomes 1 December of the same year (every First and
#    Stagecoach weekday journey was removed on Tue 1 Dec 2026 and 31 Dec got
#    nothing). Only timetables whose period covers 1 Dec are affected; the
#    Christmas timetables that hold the real New Year's Eve journeys lose their
#    entries entirely. Corrected in fix_bods_calendar() (undo 1 Dec, copy
#    Christmas Eve to New Year's Eve) and checked in check_nye_copies(). A feed
#    published after 24 Dec has no Christmas Eve left to copy, so New Year's Eve
#    is then carried forward from the previous build (--previous-db).
# 2. A displacement code (ChristmasDayHoliday, BoxingDayHoliday,
#    NewYearsDayHoliday: the weekday a holiday is moved to when it falls at a
#    weekend) is written on the holiday itself when there is no displacement,
#    and "not running" wins over "running". First's journeys marked "runs on New
#    Year's Day, not on the New Year's Day holiday" were removed on Fri 1 Jan
#    2027. Corrected in restore_holiday_collisions().
# 3. calendar_dates.txt stops at feed start + 9 months, while calendars run to
#    each timetable version's start + 9 months, so the last weeks have no
#    exceptions at all (Mon 30 Aug 2027 ran a normal Monday service). Missing
#    bank holidays are inferred from how each service treats the same-weekday
#    holidays it does have (fix_bods_calendar()).

def ymd(d: dt.date) -> int:
    return int(d.strftime("%Y%m%d"))


def to_date(day: int) -> dt.date:
    return dt.date(day // 10000, day // 100 % 100, day % 100)


def shift(day: int, days: int) -> int:
    """YYYYMMDD integer moved by a number of days (real date arithmetic)."""
    return ymd(to_date(day) + dt.timedelta(days=days))


def easter(year: int) -> dt.date:
    """Easter Sunday (Gregorian; anonymous algorithm)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = divmod(b, 4)
    g = (b - (b + 8) // 25 + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return dt.date(year, month, day + 1)


def bank_holidays(year: int) -> dict[str, dt.date | None]:
    """England and Wales holidays of `year` under their TransXChange codes.

    The *Holiday codes are the weekday a holiday is moved to when it falls at a
    weekend, and None when it isn't moved. Uses the standing rules; one-off
    changes by proclamation (e.g. Spring bank holiday moved for a jubilee) are
    not known here, and operators give those as OtherPublicHoliday dates anyway.
    """
    def monday_on_or_after(d: dt.date) -> dt.date:
        return d + dt.timedelta(days=-d.weekday() % 7)

    def last_monday(month: int) -> dt.date:
        d = dt.date(year, month + 1, 1) - dt.timedelta(days=1)
        return d - dt.timedelta(days=d.weekday())

    def substitute(d: dt.date, taken: set) -> dt.date | None:
        if d.weekday() < 5:
            return None
        while d.weekday() >= 5 or d in taken:
            d += dt.timedelta(days=1)
        return d

    nyd, cd, bd = dt.date(year, 1, 1), dt.date(year, 12, 25), dt.date(year, 12, 26)
    taken = {bd} if bd.weekday() < 5 else set()
    cdh = substitute(cd, taken)
    bdh = substitute(bd, taken | {cdh})
    return {"NewYearsDay": nyd, "NewYearsDayHoliday": substitute(nyd, set()),
            "GoodFriday": easter(year) - dt.timedelta(days=2),
            "EasterMonday": easter(year) + dt.timedelta(days=1),
            "MayDay": monday_on_or_after(dt.date(year, 5, 1)), "SpringBank": last_monday(5),
            "LateSummerBankHolidayNotScotland": last_monday(8),
            "ChristmasEve": dt.date(year, 12, 24), "ChristmasDay": cd, "ChristmasDayHoliday": cdh,
            "BoxingDay": bd, "BoxingDayHoliday": bdh, "NewYearsEve": dt.date(year, 12, 31)}


# Holidays outside the Christmas period, which operators treat alike from one to the
# next (in the Dec 2026 TXC of First, Stagecoach, East Yorkshire and TLC, all but 1 of
# about 70,000 journeys treat the four Monday holidays identically).
ORDINARY_HOLIDAYS = ("GoodFriday", "EasterMonday", "MayDay", "SpringBank", "LateSummerBankHolidayNotScotland")
CHRISTMAS_HOLIDAYS = ("ChristmasDay", "ChristmasDayHoliday", "BoxingDay", "BoxingDayHoliday",
                      "NewYearsDay", "NewYearsDayHoliday")
COLLIDING = (("ChristmasDay", "ChristmasDayHoliday"), ("BoxingDay", "BoxingDayHoliday"),
             ("NewYearsDay", "NewYearsDayHoliday"))
DAY_COLS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def holiday_dates(years) -> dict[int, str]:
    """YYYYMMDD -> TXC code for every holiday of the given years."""
    return {ymd(d): code for y in years for code, d in bank_holidays(y).items() if d}


def isolated_exceptions(exc: dict[str, dict[int, int]], day: int) -> int:
    """Services with an exception on `day` but not the same one a week before or after.

    Real weekly patterns (school days, every-Tuesday removals) repeat a week
    apart; a converter mistake on one date does not.
    """
    before, after = shift(day, -7), shift(day, 7)
    return sum(1 for e in exc.values()
               if (t := e.get(day)) is not None and e.get(before) != t and e.get(after) != t)


def nye_status(exc: dict[str, dict[int, int]], year: int) -> tuple[str, int, int]:
    """Whether the feed carries New Year's Eve: ("present" | "missing" | "unknown", n24, mirrored).

    First and Stagecoach give New Year's Eve the same status as Christmas Eve on
    every journey, so in a correct feed most services with a Christmas Eve
    exception have the same exception on 31 Dec.
    """
    dec24, dec31 = year * 10000 + 1224, year * 10000 + 1231
    n24 = sum(1 for e in exc.values() if dec24 in e)
    mirrored = sum(1 for e in exc.values() if dec24 in e and e.get(dec31) == e[dec24])
    if n24 < 50:
        return "unknown", n24, mirrored
    return ("missing" if mirrored < n24 / 2 else "present"), n24, mirrored


def fix_bods_calendar(cal: dict, exc: dict[str, dict[int, int]]) -> tuple[list[tuple], list[str]]:
    """Undo BODS's feed-wide calendar faults in place (see the notes above).

    `cal` maps service_id -> calendar.txt row (date-list services have none);
    `exc` maps service_id -> {YYYYMMDD: exception_type}.
    Returns (changes, notes): changes are (service_id, date, old type, new type, reason),
    with None meaning no exception and reason one of "nye-1dec", "nye-copy",
    "holiday-inferred"; notes say what was detected.
    """
    changes: list[tuple] = []
    notes: list[str] = []
    dates = {d for e in exc.values() for d in e}
    if not dates:
        return changes, notes
    horizon = max(dates)  # last day BODS gave any exception for
    feed_end = max([*dates, *(int(c["end_date"]) for c in cal.values())])
    feed_start = min([*dates, *(int(c["start_date"]) for c in cal.values())])

    for year in sorted({d // 10000 for d in dates}):
        dec1, dec31 = year * 10000 + 1201, year * 10000 + 1231
        status, n24, mirrored = nye_status(exc, year)

        # 1 Dec: far more one-off exceptions than any ordinary day while New Year's Eve
        # is missing. (Comparing one-off exceptions on 31 Dec instead would never block:
        # genuine New Year's Eve rows repeat Christmas Eve's, so they are never one-off.)
        if dec1 in dates:
            n1 = isolated_exceptions(exc, dec1)
            typical = sorted(isolated_exceptions(exc, shift(dec1, k)) for k in range(1, 18))[8]
            fire = n1 >= max(30, 5 * typical) and status != "present"
            notes.append(f"{year}-12-01: {n1} one-off exceptions (typical day {typical}; New Year's Eve "
                         f"{status}, {mirrored} of {n24} Christmas Eve exceptions repeated on 31 Dec): "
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
                    changes.append((sid, dec1, t, e.get(dec1), "nye-1dec"))

        # 31 Dec: First and Stagecoach treat New Year's Eve exactly like Christmas Eve
        # (all 55,693 of their journeys in the Dec 2026 TXC), and Christmas Eve converts
        # correctly. Whether the Christmas Eve timetable is still the one in force on
        # 31 Dec is checked per route by check_nye_copies().
        if dec31 <= feed_end and year * 10000 + 1224 in dates:
            fire = status == "missing"
            notes.append(f"{year}-12-31: {mirrored} of {n24} Christmas Eve exceptions repeated: "
                         + ("New Year's Eve missing, copying Christmas Eve" if fire else f"New Year's Eve {status}"))
            if fire:
                dec24 = year * 10000 + 1224
                for sid, e in exc.items():
                    if dec24 in e and dec31 not in e:
                        e[dec31] = e[dec24]
                        changes.append((sid, dec31, None, e[dec31], "nye-copy"))

    c, n = infer_missing_holidays(cal, exc, dates, horizon, feed_start, feed_end)
    return changes + c, notes + n


def infer_missing_holidays(cal: dict, exc: dict[str, dict[int, int]], dates: set[int], horizon: int,
                           feed_start: int, feed_end: int) -> tuple[list[tuple], list[str]]:
    """Fill bank holidays the feed has no exceptions for, from each service's same-weekday holidays.

    A holiday is missing when it lies past the last exception date in the feed
    (BODS stops calendar_dates.txt at feed start + 9 months) or has under a tenth
    of the exceptions of the feed's other ordinary holidays. A service gets the
    exception it has on every other ordinary holiday on the same weekday within
    its own dates (all removals, or all additions); with no such holiday, or a
    mix, it is left alone.
    """
    changes: list[tuple] = []
    notes: list[str] = []
    years = range(feed_start // 10000, feed_end // 10000 + 1)
    hols = holiday_dates(years)
    count = defaultdict(int)
    for e in exc.values():
        for d in e:
            if d in hols:
                count[d] += 1
    ordinary = sorted(d for d, code in hols.items() if code in ORDINARY_HOLIDAYS and feed_start <= d <= feed_end)
    supplied = [d for d in ordinary if d <= horizon]

    def missing(day: int) -> bool:
        if day > horizon:
            return True
        others = [count[d] for d in supplied if d != day]
        return bool(others) and count[day] * 10 < sorted(others)[len(others) // 2]

    lost = [d for d in ordinary if missing(d)]
    peers_of = {d: [p for p in ordinary if p not in lost and to_date(p).weekday() == to_date(d).weekday()]
                for d in lost}
    for day in lost:
        col = DAY_COLS[to_date(day).weekday()]
        made, unsure, no_evidence = defaultdict(int), 0, 0
        for sid in set(cal) | set(exc):
            c, e = cal.get(sid), exc.get(sid, {})
            if day in e:
                continue
            if c:
                lo, hi = int(c["start_date"]), int(c["end_date"])
                if not lo <= day <= hi:
                    continue
                peers = [p for p in peers_of[day] if lo <= p <= hi]
            else:
                listed = [d for d, t in e.items() if t == 1]
                if not listed:
                    continue
                peers = [p for p in peers_of[day] if p >= min(listed)]
            seen = {e.get(p) for p in peers}
            if not peers:
                no_evidence += bool(c and c[col] == "1")
                continue
            if len(seen) > 1:
                unsure += 1
                continue
            t = seen.pop()
            if t is None or (t == 2 and not (c and c[col] == "1")):
                continue  # no exception needed: the service runs, or wouldn't run anyway
            exc.setdefault(sid, {})[day] = t
            made[t] += 1
            changes.append((sid, day, None, t, "holiday-inferred"))
        why = "after the feed's last exception date" if day > horizon else "far fewer than other holidays"
        notes.append(f"{to_date(day)} ({hols[day]}): {count[day]} exceptions, {why}; inferred from "
                     f"{', '.join(str(to_date(p)) for p in peers_of[day]) or 'no other holiday'}: "
                     f"{made[2]} removals, {made[1]} additions; left alone: {unsure} with mixed evidence, "
                     f"{no_evidence} with none")
    # The Christmas holidays have no like-for-like peers: report them, don't guess.
    for d, code in sorted(hols.items()):
        if code in CHRISTMAS_HOLIDAYS and feed_start <= d <= feed_end and d not in ordinary and missing(d):
            notes.append(f"{to_date(d)} ({code}): {count[d]} exceptions, missing from the feed; not corrected")
    return changes, notes


def restore_holiday_collisions(keys, cal: dict, exc: dict[str, dict[int, int]]) -> dict[tuple[str, int], int]:
    """Holiday runs BODS removed by writing a displacement code on the holiday itself.

    `keys` are the (service_id, last day; 0 = as given) pairs written to the
    database. A holiday collides when it falls on a weekday, so it isn't moved:
    BODS then writes e.g. NewYearsDayHoliday on 1 Jan, and a journey marked "runs
    on New Year's Day, not on the New Year's Day holiday" ends up removed.

    The removal can't be told from a genuine one by itself. A service is
    restored only when its timetable version, as cut off, would run on that one
    holiday and on no other day: a holiday timetable (First's 27 Dec 2026 version
    exists for Fri 1 Jan alone), which nobody publishes in order not to run.
    Services removed on every day of their version (school buses over Christmas)
    run on other weekdays of it, so are left alone.

    An open-ended calendar left uncut on a route (BODS split the line's versions
    across route ids, so no later version was seen there) is taken to end where
    the same service is cut on other routes. Returns {key: holiday}.
    """
    colliding = {ymd(h[day]) for y in {d // 10000 for e in exc.values() for d in e}
                 for h in [bank_holidays(y)] for day, sub in COLLIDING if h[sub] is None}
    restored = {}
    keys = list(keys)
    seen_cap: dict[str, int] = {}
    for gid, cap in keys:
        if cap:
            seen_cap[gid] = min(cap, seen_cap.get(gid, cap))
    for gid, cap in keys:
        c, e = cal.get(gid), exc.get(gid, {})
        if not c or any(t == 1 for t in e.values()):
            continue
        start, end = int(c["start_date"]), int(c["end_date"])
        if cap:
            end = min(end, cap)
        elif gid in seen_cap and open_ended(c):
            end = min(end, seen_cap[gid])
        if start > end or (to_date(end) - to_date(start)).days >= 14:
            continue  # two weeks or more hold every weekday at least twice
        days = [d for d in (shift(start, k) for k in range((to_date(end) - to_date(start)).days + 1))
                if c[DAY_COLS[to_date(d).weekday()]] == "1"]
        if len(days) == 1 and days[0] in colliding and e.get(days[0]) == 2:
            restored[(gid, cap)] = days[0]
    return restored


def check_nye_copies(route_services: dict[str, set[str]], cal: dict, exc: dict[str, dict[int, int]],
                     caps: dict[tuple[str, str], int], journeys: dict[tuple[str, str], set],
                     copied: set[tuple[str, int]], names: dict[str, str] | None = None
                     ) -> tuple[list[str], list[str]]:
    """Check that New Year's Eve copied from Christmas Eve belongs to the timetable in force.

    A copy made in a timetable version that is superseded before 31 Dec (First's
    20 Dec version, replaced on 27 Dec) is kept past the cut-off, because BODS
    lost the newer version's own New Year's Eve journeys. That is right only if
    the two versions run the same journeys. They are compared on ordinary days
    (no holiday, Christmas Eve or New Year's Eve) of the same weekday: the week
    before the cut-off against the week after it. Services of the newer version
    that would run on 31 Dec with no exception at all are reported too: their
    New Year's Eve status is unknown.

    `copied` holds (service_id, 31 Dec) for every copied "runs" exception;
    `names` maps route ids to the names used in warnings. Returns (notes, warnings).
    """
    notes, warnings = [], []
    if not copied:
        return notes, warnings
    hols = holiday_dates({d // 10000 for _, d in copied} | {d // 10000 + 1 for _, d in copied})

    def runs(route: str, sid: str, day: int) -> bool:
        if day > caps.get((route, sid), 99991231):
            return False
        t = exc.get(sid, {}).get(day)
        if t is not None:
            return t == 1
        c = cal.get(sid)
        return bool(c) and c[DAY_COLS[to_date(day).weekday()]] == "1" and int(c["start_date"]) <= day <= int(c["end_date"])

    def timetable(route: str, day: int) -> set:
        return {j for s in route_services[route] if runs(route, s, day) for j in journeys.get((route, s), ())}

    for nye in sorted({d for _, d in copied}):
        confirmed = 0
        for route, sids in sorted(route_services.items()):
            if not any(journeys.get((route, s)) for s in sids):
                continue  # no journeys in the area
            name = (names or {}).get(route, route)
            cuts = {caps[(route, s)] for s in sids if (s, nye) in copied and caps.get((route, s), 99991231) < nye}
            for cap in sorted(cuts):
                before = [shift(cap, -k) for k in range(6, -1, -1)]
                after = [shift(cap, k) for k in range(1, 8)]
                pairs = [(b, a) for b in before for a in after
                         if to_date(b).weekday() == to_date(a).weekday() and b not in hols and a not in hols]
                pairs = [(b, a) for b, a in pairs if timetable(route, b) or timetable(route, a)]
                differ = [(b, a) for b, a in pairs if timetable(route, b) != timetable(route, a)]
                if pairs and not differ:
                    confirmed += 1
                else:
                    detail = (f"they differ on {', '.join(f'{to_date(b):%a}' for b, _ in differ)}" if pairs
                              else "no ordinary day to compare")
                    warnings.append(f"route {name}: New Year's Eve {nye} copied from the timetable that "
                                    f"ends {cap}, but {detail} with the one starting {shift(cap, 1)}")
            # Newer versions that started after Christmas Eve and say nothing about 31 Dec.
            dec24 = shift(nye, -7)
            for s in sorted(sids):
                c = cal.get(s)
                if (c and dec24 < int(c["start_date"]) <= nye and nye not in exc.get(s, {})
                        and runs(route, s, nye) and journeys.get((route, s))):
                    warnings.append(f"route {name}: service {s} starts {c['start_date']} and runs on "
                                    f"{nye} with no New Year's Eve information")
        notes.append(f"{nye}: New Year's Eve copied across a timetable change on {confirmed} routes "
                     f"with matching journeys")
    return notes, warnings


def nye_needs_carrying(exc: dict[str, dict[int, int]], year: int, feed_start: int, since_i: int) -> bool:
    """True when this build can't work out New Year's Eve from the feed itself.

    BODS never converts New Year's Eve (see above); the build copies it from
    Christmas Eve, but a feed published after 24 Dec has no Christmas Eve rows
    left. Then New Year's Eve must come from the previous build (--previous-db).
    """
    dec24, dec31 = year * 10000 + 1224, year * 10000 + 1231
    n24 = sum(1 for e in exc.values() if dec24 in e)
    return n24 < 50 and dec31 >= since_i and (dec24 < feed_start or dec24 < since_i)


TripKey = tuple  # (noc, route short name, stop ATCO codes, first departure in seconds)


def previous_day_status(path: str, nocs, day: int) -> tuple[Counter, Counter, str]:
    """Read a previously built database: how many trips per TripKey it has, and how
    many of them run on `day` under the app's rule. Returns (running, total, version).
    Raises ValueError if the database can't be used."""
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        meta = dict(con.execute("SELECT key, value FROM meta"))
        services = {sid: (bits, sd, ed) for sid, bits, sd, ed in
                    con.execute("SELECT id, days, start_date, end_date FROM services")}
        on_day = dict(con.execute("SELECT service_id, type FROM service_exceptions WHERE date = ?", (day,)))
        stops = defaultdict(list)
        for pid, atco in con.execute("""SELECT ps.pattern_id, s.atco FROM pattern_stops ps
                                        JOIN stops s ON s.id = ps.stop_id ORDER BY ps.pattern_id, ps.idx"""):
            stops[pid].append(atco)
        rows = con.execute("""SELECT a.noc, r.short_name, t.pattern_id, t.start_time, t.service_id FROM trips t
                              JOIN patterns p ON p.id = t.pattern_id JOIN routes r ON r.id = p.route_id
                              JOIN agencies a ON a.id = r.agency_id""").fetchall()
        con.close()
    except sqlite3.Error as e:
        raise ValueError(f"can't read previous database {path}: {e}") from e
    built_for = meta.get("built_for", "")
    if not built_for or ymd(dt.date.fromisoformat(built_for)) > day:
        raise ValueError(f"previous database was built for {built_for or 'an unknown date'}, after {day}")
    weekday = to_date(day).weekday()
    running, total = Counter(), Counter()
    for noc, short, pid, start, sid in rows:
        if noc not in nocs:
            continue
        key = (noc, short, tuple(stops[pid]), start)
        total[key] += 1
        t = on_day.get(sid)
        bits, sd, ed = services[sid]
        if t == 1 or (t is None and bits & (1 << weekday) and sd <= day <= ed):
            running[key] += 1
    if not running:
        raise ValueError(f"previous database runs no trips on {day}")
    return running, total, meta.get("version", "?")


def carry_day_status(new_keys: dict[str, TripKey], running: Counter, total: Counter,
                     rank) -> dict[str, int]:
    """Give new trips the running status the previous build had on one day.

    `new_keys` maps trip_id -> TripKey. A journey the previous build had k
    running copies of gets k running trips here (1) and the rest removed (2),
    so a journey present in several timetable versions still runs once. The
    trips chosen to run are those with the lowest `rank(trip_id)`. Journeys the
    previous build didn't have are left out of the result.
    """
    groups = defaultdict(list)
    for tid, key in new_keys.items():
        if total[key]:
            groups[key].append(tid)
    out = {}
    for key, tids in groups.items():
        tids.sort(key=lambda t: (rank(t), t))
        for i, tid in enumerate(tids):
            out[tid] = 1 if i < running[key] else 2
    return out


# --- superseded timetable versions ------------------------------------------
#
# Operators (First, notably) publish each new timetable version with no end
# date: a term timetable, then Christmas versions from 20 and 27 Dec, then a new
# term timetable from 3 Jan. In TransXChange a newer version replaces the older
# one from its start date, but BODS gives every open-ended version its own
# calendar running 9 months from its start, so all of them run at once
# (in the 2026-11-27 feed, four First timetables on the same route on 5 Jan).
# BODS's 9-month end date is the signature of "no end date given", so only
# those calendars are cut short, at the day before the route's next version.

def months_later(day: int, months: int) -> dt.date:
    d = dt.date(day // 10000, day // 100 % 100, day % 100)
    y, m = divmod(d.month - 1 + months, 12)
    y, m = d.year + y, m + 1
    last = (dt.date(y + m // 12, m % 12 + 1, 1) - dt.timedelta(days=1)).day
    return dt.date(y, m, min(d.day, last))


def open_ended(c: dict) -> bool:
    """A calendar whose end BODS filled in as start + 9 months (allowing a few days' slack)."""
    end = int(c["end_date"])
    target = months_later(int(c["start_date"]), 9)
    return abs((dt.date(end // 10000, end // 100 % 100, end % 100) - target).days) <= 3


def version_end_caps(route_services: dict[str, set[str]], cal: dict,
                     exc: dict[str, dict[int, int]]) -> dict[tuple[str, str], int]:
    """(route_id, service_id) -> last day that service should run on that route.

    `route_services` maps each route to the services its trips use. A route's
    versions are the start dates of its calendars; a version is superseded by
    the route's next version only if BODS gave it the open-ended 9-month end.
    A date-list service (no calendar row) belongs to the latest version that
    started on or before its first listed date, and is cut off with it.
    """
    caps = {}
    for route, sids in route_services.items():
        starts = sorted({int(cal[s]["start_date"]) for s in sids if s in cal})
        unbounded = {int(cal[s]["start_date"]) for s in sids if s in cal and open_ended(cal[s])}
        for s in sids:
            if s in cal:
                start = int(cal[s]["start_date"])
                if start not in unbounded or not open_ended(cal[s]):
                    continue
            else:
                listed = [d for d, t in exc.get(s, {}).items() if t == 1]
                own = [v for v in starts if listed and v <= min(listed)]
                if not own or own[-1] not in unbounded:
                    continue
                start = own[-1]
            later = [d for d in starts if d > start]
            if later:
                caps[(route, s)] = shift(later[0], -1)
    return caps


def date_list_caps(route_services: dict[str, set[str]], cal: dict, exc: dict[str, dict[int, int]],
                   journeys: dict[tuple[str, str], set]) -> dict[tuple[str, str], int]:
    """Cut-offs for date-list services replaced by a newer date list on the same route.

    Routes that run only on listed dates (school buses) have no calendar
    versions to go by. A newer list replaces an older one when it repeats the
    older one's journeys (`journeys[(route, service)]` = set of (stops, start
    time)) and lists some of the same days; the older list then ends the day
    before the newer one starts.
    """
    caps = {}
    for route, sids in route_services.items():
        lists = {s: sorted(d for d, t in exc.get(s, {}).items() if t == 1) for s in sids if s not in cal}
        lists = {s: d for s, d in lists.items() if d}
        for old, old_days in lists.items():
            for new, new_days in lists.items():
                first = new_days[0]
                if first <= old_days[0] or not journeys.get((route, old), set()) & journeys.get((route, new), set()):
                    continue
                if {d for d in old_days if d >= first} & set(new_days):
                    caps[(route, old)] = min(caps.get((route, old), 99991231), shift(first, -1))
    return caps


# --- build ----------------------------------------------------------------

def build(gtfs_path: str, naptan_path: str | None, out_path: str, nocs, bbox, today: dt.date,
          previous_db: str | None = None) -> dict:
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
    feed_start = min([*(d for e in exc.values() for d in e), *(int(c["start_date"]) for c in cal.values())],
                     default=since_i)
    # New Year's Eve from the previous build, when the feed no longer has Christmas Eve to copy.
    carry_day, carry_prev = None, None
    if nye_needs_carrying(exc, since_i // 10000, feed_start, since_i):
        carry_day = since_i // 10000 * 10000 + 1231
        if not previous_db:
            log(f"calendar WARNING: no Christmas Eve in the feed to copy to {carry_day}, and no --previous-db")
        else:
            try:
                carry_prev = previous_day_status(previous_db, nocs, carry_day)
                log(f"New Year's Eve {carry_day}: carrying forward from {previous_db} "
                    f"(version {carry_prev[2]}, {sum(carry_prev[0].values())} trips running)")
            except ValueError as e:
                log(f"calendar WARNING: New Year's Eve can't be carried forward: {e}")
    # Before anything reads the exceptions or drops past dates.
    cal_changes, cal_notes = fix_bods_calendar(cal, exc)
    for note in cal_notes:
        log(f"calendar check: {note}")

    def service_alive(sid: str) -> bool:
        c = cal.get(sid)
        if c and int(c["end_date"]) >= since_i:
            return True
        return any(d >= since_i and t == 1 for d, t in exc.get(sid, {}).items())

    # When carrying New Year's Eve forward, also read trips whose dates are all past: the
    # Christmas Eve/New Year's Eve journeys are among them. Unmatched ones are dropped below.
    cand_trips = {r["trip_id"]: r for r in read_csv(zf, "trips.txt")
                  if r["route_id"] in routes and (carry_prev or service_alive(r["service_id"]))}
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
    carry_keys: dict[str, tuple] = {}
    if carry_prev:
        noc_of = {aid: noc for aid, noc, _ in agencies.values()}
        for tid, rows in trips.items():
            r = routes[cand_trips[tid]["route_id"]]
            carry_keys[tid] = (noc_of[r[1]], r[2], tuple(s for _, s, *_ in rows), rows[0][3])
        dead = {t for t, r in cand_trips.items() if not service_alive(r["service_id"])
                and not carry_prev[0][carry_keys.get(t)]}
        for t in dead:
            cand_trips.pop(t)
            trips.pop(t, None)
            carry_keys.pop(t, None)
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
    caps = version_end_caps(route_services, cal, exc)
    journeys = defaultdict(set)  # (route, service) -> {(stops, start time)}
    for tid, rows in trips.items():
        t = cand_trips[tid]
        journeys[(t["route_id"], t["service_id"])].add((tuple(s for _, s, *_ in rows), rows[0][3]))
    for key, cap in date_list_caps(route_services, cal, exc, journeys).items():
        caps.setdefault(key, cap)
    # New Year's Eve copied from Christmas Eve survives a cut-off: BODS dropped the newer
    # Christmas version's own New Year's Eve, so these are the only ones (checked below).
    copied = {(gid, day) for gid, day, _, new, why in cal_changes if why == "nye-copy" and new == 1}
    nye_notes, cal_warnings = check_nye_copies(route_services, cal, exc, caps, journeys, copied,
                                               {r: v[2] for r, v in routes.items()})
    for note in nye_notes:
        log(f"calendar check: {note}")

    carried: dict[str, int] = {}  # trip_id -> its New Year's Eve status from the previous build
    carried_note = None
    if carry_prev:
        running, total, prev_version = carry_prev

        def rank(tid: str) -> int:  # prefer the trips whose own timetable is in force on the day
            t = cand_trips[tid]
            gid, cap = t["service_id"], caps.get((t["route_id"], t["service_id"]), 0)
            if cap and carry_day > cap:
                return 2
            c, ty = cal.get(gid), exc.get(gid, {}).get(carry_day)
            if ty == 1 or (ty is None and c and c[DAY_COLS[to_date(carry_day).weekday()]] == "1"
                           and int(c["start_date"]) <= carry_day <= int(c["end_date"])):
                return 0
            return 1

        carried = carry_day_status(carry_keys, running, total, rank)
        kept = sum(1 for v in carried.values() if v == 1)
        share = kept / sum(running.values())
        log(f"New Year's Eve {carry_day}: {len(carried)} of {len(trips)} trips matched the previous build; "
            f"{kept} of its {sum(running.values())} running trips found ({share:.1%})")
        if share < 0.9:
            log(f"calendar WARNING: New Year's Eve not carried forward: too few of the previous build's "
                f"{carry_day} trips found in this feed")
            carried = {}
        else:
            carried_note = f"{carry_day}: {kept} running trips ({len(carried)} trips matched) from {prev_version}"

    def service_key(tid: str) -> tuple[str, int, int]:
        # (gtfs service, last day on this route (0 = as given), New Year's Eve carried (0 = none))
        t = cand_trips[tid]
        return t["service_id"], caps.get((t["route_id"], t["service_id"]), 0), carried.get(tid, 0)

    service_ids = {k: i for i, k in enumerate(sorted({service_key(t) for t in trips}), 1)}
    log(f"superseded timetable versions cut short: {len({r for r, _ in caps})} routes, "
        f"{sum(1 for _, cap, _ in service_ids if cap)} services")
    used_gids = {gid for gid, _, _ in service_ids}
    kind = {1: "runs", 2: "removed", None: "nothing"}
    fixes = defaultdict(int)
    for gid, day, old, new, why in cal_changes:
        if gid in used_gids and day >= since_i:
            fixes[day] += 1
            log(f"  calendar fix: service {gid} on {day}: {kind[old]} -> {kind[new]} ({why})")
    # Holiday runs lost to a displacement code written on the holiday itself; per database
    # service, since whether one qualifies depends on where its timetable version is cut off.
    restored = restore_holiday_collisions({(gid, cap) for gid, cap, _ in service_ids}, cal, exc)
    for (gid, cap), day in sorted(restored.items()):
        if day >= since_i:
            fixes[day] += 1
            log(f"  calendar fix: service {gid} (to {cap or 'end'}) on {day}: removed -> runs (holiday-collision)")
    for w in cal_warnings:
        log(f"calendar WARNING: {w}")
    warnings_note = "; ".join(cal_warnings) or "none"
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
        trip_rows.append((len(trip_rows) + 1, pid, tmid, service_ids[service_key(tid)],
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
    for (gid, cap, nye), sid in service_ids.items():
        c = cal.get(gid)
        days = sum(1 << i for i, d in enumerate(days_cols) if c and c[d] == "1")
        end = min(int(c["end_date"]), cap) if c and cap else int(c["end_date"]) if c else 0
        db.execute("INSERT INTO services VALUES (?,?,?,?)",
                   (sid, days, int(c["start_date"]) if c else 0, end))
        own = dict(exc.get(gid, {}))
        if (gid, cap) in restored:
            own[restored[(gid, cap)]] = 1
        if nye:
            own[carry_day] = nye
        db.executemany("INSERT OR REPLACE INTO service_exceptions VALUES (?,?,?)",
                       [(sid, d, ty) for d, ty in own.items()
                        if d >= since_i and (not cap or d <= cap or (gid, d) in copied
                                             or (nye and d == carry_day))])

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
            "calendar_fixes": fixes_note, "calendar_warnings": warnings_note}
    if carried_note:
        meta["nye_carried_forward"] = carried_note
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
    p.add_argument("--previous-db", help="the currently published database; New Year's Eve is carried "
                   "forward from it when the feed no longer has Christmas Eve to copy")
    a = p.parse_args(argv)
    today = dt.date.fromisoformat(a.today) if a.today else dt.date.today()
    summary = build(a.gtfs, a.naptan, a.out, tuple(a.nocs.split(",")),
                    tuple(float(x) for x in a.bbox.split(",")), today, a.previous_db)
    if a.meta_out:
        with open(a.meta_out, "w") as f:
            json.dump(summary, f, indent=2)


if __name__ == "__main__":
    main()
