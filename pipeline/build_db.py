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


# Standing holidays moved by proclamation (the code then means the new date).
# Keep in step with check_db.ONE_OFF; test_bank_holiday_tables_agree checks both.
MOVED_HOLIDAYS = {(2020, "MayDay"): dt.date(2020, 5, 8), (2022, "SpringBank"): dt.date(2022, 6, 2)}


def bank_holidays(year: int) -> dict[str, dt.date | None]:
    """England and Wales holidays of `year` under their TransXChange codes.

    The *Holiday codes are the weekday a holiday is moved to when it falls at a
    weekend, and None when it isn't moved. Standing holidays moved by
    proclamation are in MOVED_HOLIDAYS; extra one-off holidays have no code
    (operators give those as OtherPublicHoliday dates).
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
    out = {"NewYearsDay": nyd, "NewYearsDayHoliday": substitute(nyd, set()),
            "GoodFriday": easter(year) - dt.timedelta(days=2),
            "EasterMonday": easter(year) + dt.timedelta(days=1),
            "MayDay": monday_on_or_after(dt.date(year, 5, 1)), "SpringBank": last_monday(5),
            "LateSummerBankHolidayNotScotland": last_monday(8),
            "ChristmasEve": dt.date(year, 12, 24), "ChristmasDay": cd, "ChristmasDayHoliday": cdh,
            "BoxingDay": bd, "BoxingDayHoliday": bdh, "NewYearsEve": dt.date(year, 12, 31)}
    out.update({code: d for (y, code), d in MOVED_HOLIDAYS.items() if y == year})
    return out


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

    `keys` are the (service_id, blocked periods) pairs written to the database
    (see version_end_caps()). A holiday collides when it falls on a weekday, so
    it isn't moved: BODS then writes e.g. NewYearsDayHoliday on 1 Jan, and a
    journey marked "runs on New Year's Day, not on the New Year's Day holiday"
    ends up removed.

    The removal can't be told from a genuine one by itself. A service is
    restored only when its timetable version, as cut off, would run on that one
    holiday and on no other day: a holiday timetable (First's 27 Dec 2026 version
    exists for Fri 1 Jan alone), which nobody publishes in order not to run.
    Services removed on every day of their version (school buses over Christmas)
    run on other weekdays of it, so are left alone.

    An open-ended calendar left uncut on a route (no later version was seen
    there, nor inferred from the operator's other routes) is taken to end where
    the same service is cut on other routes. Returns {key: holiday}.
    """
    colliding = {ymd(h[day]) for y in {d // 10000 for e in exc.values() for d in e}
                 for h in [bank_holidays(y)] for day, sub in COLLIDING if h[sub] is None}
    restored = {}
    keys = list(keys)
    seen_cut: dict[str, int] = {}
    for gid, periods in keys:
        if cut := permanent_cut(periods):
            seen_cut[gid] = min(cut, seen_cut.get(gid, cut))
    for gid, periods in keys:
        c, e = cal.get(gid), exc.get(gid, {})
        if not c or any(t == 1 for t in e.values()):
            continue
        start, end = int(c["start_date"]), int(c["end_date"])
        if cut := permanent_cut(periods):
            end = min(end, shift(cut, -1))
        elif gid in seen_cut and open_ended(c):
            end = min(end, shift(seen_cut[gid], -1))
        if start > end or (to_date(end) - to_date(start)).days >= 14:
            continue  # two weeks or more hold every weekday at least twice
        days = [d for d in (shift(start, k) for k in range((to_date(end) - to_date(start)).days + 1))
                if c[DAY_COLS[to_date(d).weekday()]] == "1" and not is_blocked(periods, d)]
        if len(days) == 1 and days[0] in colliding and e.get(days[0]) == 2:
            restored[(gid, periods)] = days[0]
    return restored


def check_nye_copies(route_services: dict[str, set[str]], cal: dict, exc: dict[str, dict[int, int]],
                     blocked: dict[tuple[str, str], tuple], journeys: dict[tuple[str, str], set],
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
        if is_blocked(blocked.get((route, sid), ()), day):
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
            cuts = {shift(cut, -1) for s in sids if (s, nye) in copied
                    and (cut := permanent_cut(blocked.get((route, s), ()))) and cut <= nye}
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


def previous_day_status(path: str, nocs, day: int, previous: bool = True) -> tuple[Counter, Counter, str, dict]:
    """Read a previously built database: how many trips per TripKey it has, and how
    many of them run on `day` under the app's rule.

    Returns (running, total, version, journeys): `journeys` maps each running
    TripKey to its running trips in full (route, stops, shape, timings...), so a
    journey the new feed no longer has can be copied across. Raises ValueError
    if the database can't be used; with previous=False (checking this build)
    only if it can't be read."""
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        meta = dict(con.execute("SELECT key, value FROM meta"))
        services = {sid: (bits, sd, ed) for sid, bits, sd, ed in
                    con.execute("SELECT id, days, start_date, end_date FROM services")}
        on_day = dict(con.execute("SELECT service_id, type FROM service_exceptions WHERE date = ?", (day,)))
        stop_rows = {sid: row for sid, *row in con.execute(
            "SELECT id, atco, naptan_code, name, indicator, locality, bearing, lat, lon, in_area FROM stops")}
        stops = defaultdict(list)
        for pid, sid, pu, do in con.execute(
                "SELECT pattern_id, stop_id, pickup, dropoff FROM pattern_stops ORDER BY pattern_id, idx"):
            stops[pid].append((stop_rows[sid][0], pu, do))
        patterns = {pid: (direction, shape) for pid, direction, shape in
                    con.execute("SELECT id, direction, shape_id FROM patterns")}
        shapes = dict(con.execute("SELECT id, points FROM shapes"))
        timings = defaultdict(list)
        for tmid, a, d in con.execute("SELECT timing_id, arr, dep FROM timing_offsets ORDER BY timing_id, idx"):
            timings[tmid].append((a, d))
        rows = con.execute("""SELECT a.noc, r.short_name, r.long_name, t.pattern_id, t.start_time, t.service_id,
                                     t.timing_id, t.headsign, t.block, t.vj_code FROM trips t
                              JOIN patterns p ON p.id = t.pattern_id JOIN routes r ON r.id = p.route_id
                              JOIN agencies a ON a.id = r.agency_id""").fetchall()
        con.close()
    except sqlite3.Error as e:
        raise ValueError(f"can't read previous database {path}: {e}") from e
    built_for = meta.get("built_for", "")
    if previous and (not built_for or ymd(dt.date.fromisoformat(built_for)) > day):
        raise ValueError(f"previous database was built for {built_for or 'an unknown date'}, after {day}")
    weekday = to_date(day).weekday()
    stop_info = {row[0]: row[1:] for row in stop_rows.values()}  # atco -> (naptan_code, ..., in_area)
    running, total, journeys = Counter(), Counter(), defaultdict(list)
    for noc, short, long_name, pid, start, sid, tmid, headsign, block, vj in rows:
        if noc not in nocs:
            continue
        key = (noc, short, tuple(a for a, _, _ in stops[pid]), start)
        total[key] += 1
        t = on_day.get(sid)
        bits, sd, ed = services[sid]
        if t == 1 or (t is None and bits & (1 << weekday) and sd <= day <= ed):
            running[key] += 1
            direction, shape = patterns[pid]
            journeys[key].append({
                "noc": noc, "short": short, "long": long_name, "direction": direction,
                "shape": shapes.get(shape), "stops": stops[pid], "timing": timings[tmid],
                "start": start, "headsign": headsign, "block": block, "vj": vj,
                "stop_info": {a: stop_info[a] for a, _, _ in stops[pid]}})
    if previous and not running:
        raise ValueError(f"previous database runs no trips on {day}")
    return running, total, meta.get("version", "?"), dict(journeys)


def missing_journeys(running: Counter, carried_runs: Counter, journeys: dict) -> list[dict]:
    """Running trips of the previous build that no trip of the new feed stands in for.

    `carried_runs` counts, per TripKey, the new trips given "runs" on the day.
    BODS drops a timetable version once a newer one has started, so journeys
    that only ever existed in the older version (First's New Year's Eve
    journeys, in the 20 Dec version only) are not in a feed published later.
    """
    out = []
    for key, n in running.items():
        out.extend(journeys[key][:max(0, n - carried_runs[key])])
    return out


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
# BODS publishes weekly: past dates drop out of calendar_dates, versions already
# in force start on the feed's first day, and of the versions that have started
# only the latest is kept. The answer for a given day must not depend on the
# feed date, so a date list's version comes from its shapes (shared with that
# version's calendars) or its earliest exception, not its first listed date.
# One thing can't be kept: once a holiday version is the one in force, nothing
# in the feed shows it was a holiday version, so a line dropped from the next
# version (First's 1, 46 and 57) is no longer ended (the base timetable can't be
# told apart, and ending it would be worse).
#
# Cut-offs are expressed as blocked periods per (route, service): tuples of
# (first day, last day, weekday mask), FOREVER as the last day of a permanent
# cut-off. `build()` turns them into end dates and removal exceptions.

FOREVER = 99991231
ALL_DAYS = 0b1111111  # bit0 = Monday ... bit6 = Sunday, as in the services table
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
# How far back a version moved to the feed start may have started (see open_ended()). Kept short:
# an operator's own end date (a summer term, say) 9 months after an earlier day must not pass.
CLAMPED_DAYS = 31

Blocks = tuple  # tuple[tuple[int, int, int], ...]: (first, last, weekday mask)


def months_later(day: int, months: int) -> dt.date:
    d = to_date(day)
    y, m = divmod(d.month - 1 + months, 12)
    y, m = d.year + y, m + 1
    last = (dt.date(y + m // 12, m % 12 + 1, 1) - dt.timedelta(days=1)).day
    return dt.date(y, m, min(d.day, last))


def open_ended(c: dict, feed_start: int | None = None) -> bool:
    """A calendar whose end BODS filled in as start + 9 months (allowing a few days' slack).

    BODS moves the start of a version already in force up to the feed's first
    day. In the feeds seen so far it then counts the 9 months from there too
    (First's 22 Nov 2026 version: 27 Nov to 27 Aug in the 27 Nov feed), but
    should it keep the original end, a calendar starting on `feed_start` still
    counts as open-ended when its end is 9 months after a start up to
    CLAMPED_DAYS earlier.
    """
    start, end = int(c["start_date"]), to_date(int(c["end_date"]))
    if abs((end - months_later(start, 9)).days) <= 3:
        return True
    if feed_start is None or start != feed_start:
        return False
    implied = months_later(ymd(end), -9)
    return 0 <= (to_date(start) - implied).days <= CLAMPED_DAYS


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


def permanent_cut(blocks: Blocks) -> int | None:
    """First day of a cut-off on every weekday for good (the service ends the day before), if any."""
    return min((lo for lo, hi, mask in blocks if hi == FOREVER and mask == ALL_DAYS), default=None)


def shape_version_starts(service_shapes: dict[str, set[str]], cal: dict) -> dict[str, int]:
    """Date-list service -> start of the timetable version it belongs to, where shapes tell.

    BODS gives each timetable version its own shape ids (no shape in the Dec
    2026 Yorkshire feed is used by calendars of two different start dates), so
    a date list sharing shapes with calendars of a single start date belongs to
    that version; failing that, with date lists that do. Unlike its listed
    dates, this doesn't change as past dates drop out of the feed. A list whose
    shapes point to more than one start gets nothing.
    """
    by_shape: dict[str, set[str]] = defaultdict(set)
    for sid, shapes in service_shapes.items():
        for h in shapes:
            by_shape[h].add(sid)
    neighbours = {sid: set().union(*(by_shape[h] for h in shapes)) - {sid}
                  for sid, shapes in service_shapes.items() if sid not in cal}
    hints: dict[str, int] = {}
    for sid, near in neighbours.items():
        starts = {int(cal[n]["start_date"]) for n in near if n in cal}
        if len(starts) == 1:
            hints[sid] = starts.pop()
    for _ in range(3):  # through other date lists, a few steps at most
        found = {}
        for sid, near in neighbours.items():
            if sid in hints or any(n in cal for n in near):
                continue
            starts = {hints[n] for n in near if n in hints}
            if len(starts) == 1:
                found[sid] = starts.pop()
        if not found:
            break
        hints.update(found)
    return hints


def list_anchor(sid: str, exc: dict[str, dict[int, int]], hints: dict[str, int] | None) -> int | None:
    """When a date-list service's timetable version started, as far as can be told.

    From its shapes (`hints`, see shape_version_starts()), else its earliest
    exception of either type: BODS writes a version's holiday removals as well
    as its running dates only within the version's period, so these are on or
    after its start, and the removals often precede the first running day.
    """
    if hints and sid in hints:
        return hints[sid]
    return min(exc.get(sid, {}), default=None)


def route_versions(sids: set[str], cal: dict, exc: dict[str, dict[int, int]],
                   hints: dict[str, int] | None = None, feed_start: int | None = None) -> dict[int, dict]:
    """A route's versions by start date: {start: {"sids", "open", "end"}}.

    A date-list service (no calendar row) belongs to the latest version that
    started on or before its list_anchor() (none if it starts earlier).
    "open" means BODS gave the version its 9-month no-end-date signature; "end"
    is the last day of an operator-bounded version.
    """
    versions: dict[int, dict] = {}
    for s in sids:
        if s in cal:
            v = versions.setdefault(int(cal[s]["start_date"]), {"sids": set(), "open": False, "end": 0})
            v["sids"].add(s)
            if open_ended(cal[s], feed_start):
                v["open"] = True
            else:
                v["end"] = max(v["end"], int(cal[s]["end_date"]))
    starts = sorted(versions)
    for s in sids:
        if s not in cal and any(t == 1 for t in exc.get(s, {}).values()):
            anchor = list_anchor(s, exc, hints)
            own = [v for v in starts if v <= anchor]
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
                     route_names: dict[str, str] | None = None,
                     hints: dict[str, int] | None = None,
                     feed_start: int | None = None) -> dict[tuple[str, str], Blocks]:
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
        versions = all_versions[route] = route_versions(sids, cal, exc, hints, feed_start)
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
                _assign(blocks, route, versions[start]["sids"], cal, tuple(got), feed_start)
    successors = batch_successors(cut_at, route_operator or {})
    for route, start in orphans:
        nxt = successors.get(((route_operator or {}).get(route), start))
        if nxt:
            notes.append(f"route {name(route)}: missing from its operator's version from {nxt}; "
                         f"version from {start} ends {shift(nxt, -1)}")
            _assign(blocks, route, all_versions[route][start]["sids"], cal, ((nxt, FOREVER, ALL_DAYS),), feed_start)
    return blocks


def _assign(blocks: dict, route: str, sids: set[str], cal: dict, periods: Blocks,
            feed_start: int | None = None) -> None:
    for s in sids:
        if s in cal and not open_ended(cal[s], feed_start):
            continue  # the operator's own end date stands
        blocks[(route, s)] = merge_blocks(blocks.get((route, s), ()), periods)


def date_list_caps(route_services: dict[str, set[str]], cal: dict, exc: dict[str, dict[int, int]],
                   journeys: dict[tuple[str, str], set],
                   hints: dict[str, int] | None = None) -> dict[tuple[str, str], Blocks]:
    """Blocked days for date-list services overlapped by a newer date list on the same route.

    Routes that run only on listed dates (school buses) have no calendar
    versions to go by. A list is newer when its version started later
    (list_anchor(); not its first listed date, which moves as past dates drop
    out of the feed: on 28 Dec the autumn and spring term lists both start on
    4 Jan). A newer list takes over from an older one when it repeats some of
    the older one's journeys (`journeys[(route, service)]` = set of (stops,
    start time)) and lists some of the same days. The older list then stops
    running between the newer list's first and last dates, on the weekdays the
    newer list runs; its dates outside that span are kept (a short list, such
    as exam week, does not end the term's list).
    """
    out: dict[tuple[str, str], Blocks] = {}
    for route, sids in route_services.items():
        lists = {s: sorted(d for d, t in exc.get(s, {}).items() if t == 1) for s in sids if s not in cal}
        lists = {s: d for s, d in lists.items() if d}
        anchor = {s: list_anchor(s, exc, hints) for s in lists}
        for old, old_days in lists.items():
            for new, new_days in lists.items():
                first, last = new_days[0], new_days[-1]
                if anchor[new] <= anchor[old] \
                        or not journeys.get((route, old), set()) & journeys.get((route, new), set()):
                    continue
                if {d for d in old_days if d >= first} & set(new_days):
                    mask = 0
                    for d in new_days:
                        mask |= 1 << to_date(d).weekday()
                    out[(route, old)] = merge_blocks(out.get((route, old), ()), ((first, last, mask),))
    return out


def cut_offs(route_services: dict[str, set[str]], cal: dict, exc: dict[str, dict[int, int]],
             counts: dict, journeys: dict, service_shapes: dict[str, set[str]], feed_start: int | None,
             route_operator: dict[str, str], notes: list[str] | None = None,
             route_names: dict[str, str] | None = None) -> dict[tuple[str, str], Blocks]:
    """All blocked periods per (route, service): superseded versions and overlapped date lists.

    Uses nothing that changes as the feed moves on except the past dates
    themselves, so feeds published on different dates give the same answer for
    the days they share (see shape_version_starts() and open_ended()).
    """
    hints = shape_version_starts(service_shapes, cal)
    blocked = version_end_caps(route_services, cal, exc, counts, journeys, route_operator, notes,
                               route_names, hints, feed_start)
    for key, extra in date_list_caps(route_services, cal, exc, journeys, hints).items():
        blocked[key] = merge_blocks(blocked.get(key, ()), extra)
    return blocked


def service_rows(c: dict | None, e: dict[int, int], blocks: Blocks, since: int,
                 protected: set[int]) -> tuple[int, int, dict[int, int]]:
    """(start, end, {date: exception type}) to store for a service with blocked periods.

    A cut-off on every weekday to the end becomes the end date; exceptions on
    blocked days are dropped, and other blocked days the calendar would run on
    become removals. `protected` dates (added by the calendar fix) are kept.
    """
    start, end = (int(c["start_date"]), int(c["end_date"])) if c else (0, 0)
    cut = permanent_cut(blocks)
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
    journeys = defaultdict(set)  # (route, service) -> {(stops, start time)}
    counts = defaultdict(int)     # (route, service) -> trips in the area
    for tid, rows in trips.items():
        t = cand_trips[tid]
        journeys[(t["route_id"], t["service_id"])].add((tuple(s for _, s, *_ in rows), rows[0][3]))
        counts[(t["route_id"], t["service_id"])] += 1
    service_shapes = defaultdict(set)
    for t in cand_trips.values():
        if t.get("shape_id"):
            service_shapes[t["service_id"]].add(t["shape_id"])
    version_notes: list[str] = []
    blocked = cut_offs(route_services, cal, exc, counts, journeys, service_shapes, feed_start,
                       {r: v[1] for r, v in routes.items()}, version_notes,
                       {r: f"{v[2]} ({r})" for r, v in routes.items()})
    for note in version_notes:
        log(f"  timetable versions: {note}")
    # New Year's Eve copied from Christmas Eve survives a cut-off: BODS dropped the newer
    # Christmas version's own New Year's Eve, so these are the only ones (checked below).
    copied = {(gid, day) for gid, day, _, new, why in cal_changes if why == "nye-copy" and new == 1}
    nye_notes, cal_warnings = check_nye_copies(route_services, cal, exc, blocked, journeys, copied,
                                               {r: v[2] for r, v in routes.items()})
    for note in nye_notes:
        log(f"calendar check: {note}")

    carried: dict[str, int] = {}  # trip_id -> its New Year's Eve status from the previous build
    imported: list[dict] = []     # previous build's New Year's Eve trips the feed no longer has
    if carry_prev:
        running, total, prev_version, prev_journeys = carry_prev

        def rank(tid: str) -> int:  # prefer the trips whose own timetable is in force on the day
            t = cand_trips[tid]
            gid = t["service_id"]
            if is_blocked(blocked.get((t["route_id"], gid), ()), carry_day):
                return 2
            return 0 if runs_on(cal.get(gid), exc.get(gid, {}), carry_day) else 1

        carried = carry_day_status(carry_keys, running, total, rank)
        carried_runs = Counter(carry_keys[t] for t, v in carried.items() if v == 1)
        imported = [j for j in missing_journeys(running, carried_runs, prev_journeys)
                    if j["noc"] in {noc for _, noc, _ in agencies.values()}]
        log(f"New Year's Eve {carry_day}: {len(carried)} of {len(trips)} trips matched the previous build; "
            f"{sum(carried_runs.values())} of its {sum(running.values())} running trips found in the feed, "
            f"{len(imported)} copied from it")

    def service_key(tid: str) -> tuple[str, Blocks, int]:
        # (gtfs service, blocked periods on this route, New Year's Eve carried (0 = none))
        t = cand_trips[tid]
        return t["service_id"], blocked.get((t["route_id"], t["service_id"]), ()), carried.get(tid, 0)

    service_ids = {k: i for i, k in enumerate(sorted({service_key(t) for t in trips}), 1)}
    log(f"superseded timetable versions cut short: {len({r for r, _ in blocked})} routes, "
        f"{sum(1 for _, b, _ in service_ids if b)} services")
    used_gids = {gid for gid, _, _ in service_ids}
    kind = {1: "runs", 2: "removed", None: "nothing"}
    fixes = defaultdict(int)
    for gid, day, old, new, why in cal_changes:
        if gid in used_gids and day >= since_i:
            fixes[day] += 1
            log(f"  calendar fix: service {gid} on {day}: {kind[old]} -> {kind[new]} ({why})")
    # Holiday runs lost to a displacement code written on the holiday itself; per database
    # service, since whether one qualifies depends on where its timetable version is cut off.
    restored = restore_holiday_collisions({(gid, periods) for gid, periods, _ in service_ids}, cal, exc)
    for (gid, periods), day in sorted(restored.items()):
        if day >= since_i:
            fixes[day] += 1
            cut = permanent_cut(periods)
            log(f"  calendar fix: service {gid} (to {shift(cut, -1) if cut else 'end'}) on {day}: "
                f"removed -> runs (holiday-collision)")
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
    # Journeys copied from the previous build run on New Year's Eve only, on a service of their own.
    extra_stops: dict[str, tuple] = {}  # atco -> previous build's stop row (without id)
    if imported:
        prev_service = ("", (), 1)
        service_ids[prev_service] = len(service_ids) + 1
        agency_of = {noc: aid for aid, noc, _ in agencies.values()}
        route_of = {}
        for gid_r, (rid, aid, short, _) in sorted(routes.items(), key=lambda kv: kv[1][0]):
            route_of.setdefault((aid, short), rid)
        for j in imported:
            aid = agency_of[j["noc"]]
            if (aid, j["short"]) not in route_of:
                rid = len(routes) + 1
                routes[f"previous:{j['noc']}:{j['short']}"] = (rid, aid, j["short"], j["long"])
                route_of[(aid, j["short"])] = rid
            for atco, _, _ in j["stops"]:
                if atco not in stop_ids:
                    stop_ids[atco] = len(stop_ids) + 1
                    if atco not in gstops:  # gone from the feed too: use the previous build's row
                        extra_stops[atco] = j["stop_info"][atco]
            shape = None
            if j["shape"]:
                if j["shape"] not in blob_ids:
                    blob_ids[j["shape"]] = len(blob_ids) + 1
                    shape_points[blob_ids[j["shape"]]] = [(la / 1e5, lo / 1e5) for la, lo in
                                                          struct.iter_unpack("<ii", j["shape"])]
                shape = blob_ids[j["shape"]]
            pkey = (route_of[(aid, j["short"])], j["direction"], shape,
                    tuple((stop_ids[a], pu, do) for a, pu, do in j["stops"]))
            pid = patterns.setdefault(pkey, len(patterns) + 1)
            tmid = timings.setdefault((pid, tuple(j["timing"])), len(timings) + 1)
            blk = blocks.setdefault(f"previous:{j['block']}", len(blocks) + 1) if j["block"] is not None else None
            trip_rows.append((len(trip_rows) + 1, pid, tmid, service_ids[prev_service], j["headsign"],
                              j["start"], blk, j["vj"]))

    # --- write ------------------------------------------------------------
    db = sqlite3.connect(out_path)
    db.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; PRAGMA page_size=4096;")
    db.executescript(SCHEMA)
    db.executemany("INSERT INTO agencies VALUES (?,?,?)", agencies.values())
    db.executemany("INSERT INTO routes VALUES (?,?,?,?)", routes.values())

    stop_rows = []
    for atco, sid in stop_ids.items():
        if atco in extra_stops:
            continue
        name, lat, lon, code = gstops[atco]
        nap = naptan.get(atco, {})
        stop_rows.append((sid, atco, nap.get("NaptanCode") or code or None,
                          nap.get("CommonName") or name, nap.get("Indicator") or None,
                          nap.get("LocalityName") or None, nap.get("Bearing") or None,
                          lat, lon, 1 if in_bbox(lat, lon, bbox) else 0))
    for atco, (code, name, indicator, locality, bearing, lat, lon, in_area) in extra_stops.items():
        stop_rows.append((stop_ids[atco], atco, code, name, indicator, locality, bearing, lat, lon, in_area))
    db.executemany("INSERT INTO stops VALUES (?,?,?,?,?,?,?,?,?,?)", stop_rows)

    for (gid, periods, nye), sid in service_ids.items():
        c = cal.get(gid)
        days = sum(1 << i for i, d in enumerate(DAY_COLS) if c and c[d] == "1")
        own = dict(exc.get(gid, {}))
        keep = {d for g, d in copied if g == gid}
        if (gid, periods) in restored:
            own[restored[(gid, periods)]] = 1
        if nye:
            own[carry_day] = nye
            keep.add(carry_day)
        start, end, rows = service_rows(c, own, periods, since_i, keep)
        db.execute("INSERT INTO services VALUES (?,?,?,?)", (sid, days, start, end))
        db.executemany("INSERT OR REPLACE INTO service_exceptions VALUES (?,?,?)",
                       [(sid, d, ty) for d, ty in sorted(rows.items())])

    db.executemany("INSERT INTO shapes VALUES (?,?)",
                   [(sid, b"".join(struct.pack("<ii", round(la * 1e5), round(lo * 1e5)) for la, lo in pts))
                    for sid, pts in shape_points.items()])

    stop_ll = {sid: (gstops[atco][1], gstops[atco][2]) if atco in gstops else extra_stops[atco][5:7]
               for atco, sid in stop_ids.items()}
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
    db.executemany("INSERT INTO meta VALUES (?,?)", meta.items())
    db.commit()
    db.execute("VACUUM")
    db.close()
    if carry_prev:
        # Reported as carried forward only if every trip the previous build ran that day runs here too.
        now_running = previous_day_status(out_path, nocs, carry_day, previous=False)[0]
        lost = carry_prev[0] - now_running
        added = now_running - carry_prev[0]
        if lost:
            log(f"calendar WARNING: New Year's Eve not carried forward: {sum(lost.values())} of the previous "
                f"build's {sum(carry_prev[0].values())} {carry_day} trips don't run in this build")
        else:
            meta["nye_carried_forward"] = (f"{carry_day}: {sum(now_running.values())} trips from "
                                           f"{carry_prev[2]} ({len(imported)} copied from it)")
            con = sqlite3.connect(out_path)
            con.execute("INSERT INTO meta VALUES ('nye_carried_forward', ?)", (meta["nye_carried_forward"],))
            con.commit()
            con.close()
            log(f"New Year's Eve carried forward: {meta['nye_carried_forward']}"
                + (f"; {sum(added.values())} more trips from this feed's own timetable" if added else ""))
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
