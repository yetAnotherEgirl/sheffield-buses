#!/usr/bin/env python3
"""Look ahead through a built timetable for days the app would get wrong.

For each operator and each day from the build date to the end of the data it
counts the trips that run, using the same rules as the app. Anything found in
the next --days days (42 by default) is a *problem*; anything found later is a
*warning*. Problems fail the workflow (after publishing); warnings are only
listed, because operators usually publish their next timetables nearer the
time. A warning turns into a problem once it comes within --days days.

Checks, per operator:
  * no trips at all in the next --days days;
  * near-empty days: an ordinary (non-bank-holiday) day under 20% of the usual
    trips for its weekday. Usual is the median over ordinary days in the next
    --days days, or the first two such days if higher (so data that runs out
    part-way through the window still shows);
  * extra service: an ordinary day over 125% of the usual level (and of the
    first two such days), as when two timetable versions run at once;
  * duplicated journeys: the same route pattern scheduled to start at the same
    time more than once on a day;
  * bank holidays (England and Wales, worked out for any year, with substitute
    days and Easter):
      - Christmas Day may have no service;
      - Boxing Day and New Year's Day are compared with each other: if one has a
        real service (100 trips, or 15% of a Sunday if less) and the other has
        under 20% of it, that's flagged (Stagecoach runs neither, First both);
      - other bank holidays (Easter, May, August and substitute days) should have
        at least 20% of the operator's usual Sunday service;
      - any bank holiday whose journeys are 90% the same as an ordinary day of
        that weekday is flagged: BODS sometimes drops a holiday from the data,
        and the app then shows a normal weekday timetable;
  * vanishing routes: a route that runs on a weekday and then never again on that
    weekday before the end of the data, usually because its next timetable isn't
    published. Every route counts, however few trips it has; it must have run on
    two such weekdays (or, Mon-Fri, on four weekdays in two weeks), and be missing
    on two before the data ends. Weekday-only routes with up to 6 trips a day, or
    that pause and resume, are taken as school routes: they stop for school
    holidays, so their gap is flagged from the likely start of term (two weeks
    on, or 1 September). A gap that starts over Christmas (19 Dec - 3 Jan) is
    flagged from the first such weekday after it. A route that only ran over
    Christmas, and is seen not to have run before, isn't expected to continue.
    With --previous (the build being replaced), the 35 days before this build's
    date count as well, so a route that stopped just before it is still seen;
  * Christmas timetables left running: trips after 3 Jan from a timetable version
    starting 19-31 December that runs on no ordinary day of the Christmas period
    it was made for (BODS gives open-ended versions nine months).

Beyond the --days window, days after an operator's data thins out for good
(every later week under half its usual service, as at BODS's nine-month horizon)
aren't checked; this is listed under "Not checked", as is anything else that
couldn't be checked.

Usage:
    python check_db.py sheffield.sqlite [--days 42] [--start YYYY-MM-DD]
                       [--previous old.sqlite] [--github] [--strict]

--github writes the report to $GITHUB_STEP_SUMMARY and `problems=true|false`
and `warnings=true|false` to $GITHUB_OUTPUT. --strict exits with status 1 when
there are problems (not warnings).
"""
from __future__ import annotations

import argparse
import datetime as dt
import functools
import os
import sqlite3
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field

EMPTY_SHARE = 0.20           # an ordinary day under this share of the usual level is near-empty
EXCESS_SHARE = 1.25          # ... and over this share has extra service
EXCESS_MIN = 50              # (and at least this many trips over)
DUPLICATE_SHARE = 0.02
HOLIDAY_MIN_SUNDAY_SHARE = 0.20    # a bank holiday should have this share of the usual Sunday service
BOXING_NEW_YEAR_REAL = 0.15        # Boxing Day / New Year's Day "has a service" at this share of a Sunday
BOXING_NEW_YEAR_REAL_TRIPS = 100   # ... or with this many trips
HOLIDAY_SAME_AS_WEEKDAY = 0.90     # share of a holiday's journeys that also run on an ordinary weekday
HORIZON_SHARE = 0.50         # beyond the window an operator's data has ended once it stays under this
SCHOOL_MAX_TRIPS = 6         # a weekday-only route with at most this many trips a day may be a school route
SCHOOL_HOLIDAY_DAYS = 14     # school holidays (other than summer) last about two weeks
HISTORY_DAYS = 35            # days before the build date taken from --previous
MAX_SCAN_DAYS = 400
DAY = dt.timedelta(days=1)
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
DAILY_KINDS = ("empty", "excess", "dups")


def ymd(d: dt.date) -> int:
    return int(d.strftime("%Y%m%d"))


def from_ymd(i: int) -> dt.date:
    return dt.date(i // 10000, i // 100 % 100, i % 100)


def fmt(d: dt.date) -> str:
    return f"{d:%a} {d.day} {d:%b %Y}"


# --- bank holidays -----------------------------------------------------------

def easter(year: int) -> dt.date:
    """Easter Sunday (Gregorian; anonymous algorithm)."""
    a, (b, c) = year % 19, divmod(year, 100)
    d, e = divmod(b, 4)
    g = (b - (b + 8) // 25 + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l_ = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_) // 451
    month, day = divmod(h + l_ - 7 * m + 114, 31)
    return dt.date(year, month, day + 1)


# Holidays moved or added by proclamation. Future ones can't be predicted; add them when announced.
MOVED = {("early_may", 1995): dt.date(1995, 5, 8), ("early_may", 2020): dt.date(2020, 5, 8),
         ("spring", 2002): dt.date(2002, 6, 4), ("spring", 2012): dt.date(2012, 6, 4),
         ("spring", 2022): dt.date(2022, 6, 2)}
ONE_OFF = {dt.date(1999, 12, 31): "Millennium holiday", dt.date(2002, 6, 3): "Golden Jubilee",
           dt.date(2011, 4, 29): "Royal wedding", dt.date(2012, 6, 5): "Diamond Jubilee",
           dt.date(2022, 6, 3): "Platinum Jubilee", dt.date(2022, 9, 19): "State funeral",
           dt.date(2023, 5, 8): "Coronation"}


@functools.lru_cache(maxsize=None)
def bank_holidays(year: int) -> dict[dt.date, tuple[str, str]]:
    """England and Wales bank holidays: {date: (kind, name)}. kind is 'christmas' (25 Dec),
    'boxing' (26 Dec), 'newyear' (1 Jan) or 'bank' (all others, including substitute days)."""
    h: dict[dt.date, tuple[str, str]] = {}
    ny = dt.date(year, 1, 1)
    h[ny] = ("newyear", "New Year's Day")
    if ny.weekday() >= 5:
        h[ny + dt.timedelta(days=7 - ny.weekday())] = ("bank", "New Year's Day (substitute)")
    e = easter(year)
    h[e - 2 * DAY] = ("bank", "Good Friday")
    h[e + DAY] = ("bank", "Easter Monday")
    may1 = dt.date(year, 5, 1)
    early_may = MOVED.get(("early_may", year), may1 + dt.timedelta(days=-may1.weekday() % 7))
    h[early_may] = ("bank", "Early May bank holiday")
    may31 = dt.date(year, 5, 31)
    h[MOVED.get(("spring", year), may31 - dt.timedelta(days=may31.weekday()))] = ("bank", "Spring bank holiday")
    aug31 = dt.date(year, 8, 31)
    h[aug31 - dt.timedelta(days=aug31.weekday())] = ("bank", "Summer bank holiday")
    xmas, boxing = dt.date(year, 12, 25), dt.date(year, 12, 26)
    h[xmas] = ("christmas", "Christmas Day")
    h[boxing] = ("boxing", "Boxing Day")
    d = dt.date(year, 12, 27)
    for day, name in ((xmas, "Christmas Day"), (boxing, "Boxing Day")):
        if day.weekday() >= 5:  # substitute: the next weekday that isn't already a holiday
            while d.weekday() >= 5 or d in h:
                d += DAY
            h[d] = ("bank", f"{name} (substitute)")
    for day, name in ONE_OFF.items():
        if day.year == year:
            h[day] = ("bank", name)
    return h


def holiday(day: dt.date) -> tuple[str, str] | None:
    return bank_holidays(day.year).get(day)


def christmas_period(d: dt.date) -> bool:
    """19 Dec - 3 Jan: Christmas timetables, school holidays."""
    return (d.month == 12 and d.day >= 19) or (d.month == 1 and d.day <= 3)


# --- reading the timetable ---------------------------------------------------

class Timetable:
    """Services, exceptions and trips, with the app's rule for whether a service runs on a day."""

    def __init__(self, db: sqlite3.Connection):
        self.services = {sid: (bits, sd, ed) for sid, bits, sd, ed in
                         db.execute("SELECT id, days, start_date, end_date FROM services")}
        self.exc: dict[int, dict[int, int]] = defaultdict(dict)
        for sid, d, t in db.execute("SELECT service_id, date, type FROM service_exceptions"):
            self.exc[sid][d] = t
        self.trips: dict[int, list] = defaultdict(list)  # service -> [(noc, route, pattern, start_time)]
        for sid, noc, route, pid, st in db.execute("""
                SELECT t.service_id, a.noc, r.short_name, t.pattern_id, t.start_time FROM trips t
                JOIN patterns p ON p.id = t.pattern_id JOIN routes r ON r.id = p.route_id
                JOIN agencies a ON a.id = r.agency_id"""):
            self.trips[sid].append((noc, route, pid, st))
        self.nocs = sorted({noc for rows in self.trips.values() for noc, *_ in rows})
        # Per service: trips per operator and per route, and the journeys that could be duplicated
        # (a pattern and start time that appears more than once in the whole timetable).
        seen = Counter((noc, pid, st) for rows in self.trips.values() for noc, _, pid, st in rows)
        self.per_noc = {sid: Counter(noc for noc, *_ in rows) for sid, rows in self.trips.items()}
        self.per_route = {sid: Counter((noc, r) for noc, r, *_ in rows) for sid, rows in self.trips.items()}
        self.shared = {sid: [(noc, pid, st) for noc, _, pid, st in rows if seen[(noc, pid, st)] > 1]
                       for sid, rows in self.trips.items()}
        ends = [ed for sid, (bits, sd, ed) in self.services.items() if bits and sid in self.trips]
        ends += [d for sid, e in self.exc.items() if sid in self.trips for d, t in e.items() if t == 1]
        self.last_day = from_ymd(max(ends)) if ends else None

    def runs(self, sid: int, day: dt.date) -> bool:  # same rule as the app's departures query
        t = self.exc[sid].get(ymd(day))
        if t is not None:
            return t == 1
        bits, sd, ed = self.services[sid]
        return bool(bits & (1 << day.weekday())) and sd <= ymd(day) <= ed

    def first_date(self, sid: int) -> dt.date | None:
        bits, sd, _ = self.services[sid]
        adds = [d for d, t in self.exc[sid].items() if t == 1]
        cands = ([sd] if bits and sd else []) + adds
        return from_ymd(min(cands)) if cands else None

    def leftover_christmas_services(self) -> dict[int, dt.date]:
        """Services from a timetable version starting 19-31 Dec that run on no ordinary (non-bank-
        holiday) day of that Christmas period: a Christmas-only version that BODS kept running."""
        out = {}
        for sid in self.trips:
            f = self.first_date(sid)
            if not f or not (f.month == 12 and f.day >= 19):
                continue
            d, end = f, dt.date(f.year + 1, 1, 3)
            while d <= end and not (self.runs(sid, d) and not holiday(d)):
                d += DAY
            if d > end:
                out[sid] = f
        return out

    def day(self, day: dt.date, leftover: dict) -> dict:
        trips, routes, left, keys = Counter(), Counter(), Counter(), Counter()
        for sid in self.trips:
            if self.runs(sid, day):
                trips.update(self.per_noc[sid])
                routes.update(self.per_route[sid])
                if sid in leftover:
                    left.update(self.per_route[sid])
                keys.update(self.shared[sid])
        dups = Counter()
        for (noc, _, _), n in keys.items():
            if n > 1:
                dups[noc] += n - 1
        return {"day": day, "trips": trips, "dups": dups, "routes": routes, "left": left}

    def journeys(self, day: dt.date, noc: str) -> Counter:
        out = Counter()
        for sid, rows in self.trips.items():
            if self.runs(sid, day):
                out.update((pid, st) for n, _, pid, st in rows if n == noc)
        return out


# --- the check ---------------------------------------------------------------

@dataclass
class Finding:
    day: dt.date
    noc: str
    kind: str
    text: str


@dataclass
class LookAhead:
    start: dt.date
    window_end: dt.date
    rows: list[dict]                        # one per day in the window, with "problems"
    warnings: list[Finding] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    horizon: dict[str, dt.date] = field(default_factory=dict)

    @property
    def problems(self) -> bool:
        return any(r["problems"] for r in self.rows)


def similarity(a: Counter, b: Counter) -> float:
    if not a or not b:
        return 0.0
    return sum((a & b).values()) / max(sum(a.values()), sum(b.values()))


def route_names(routes) -> str:
    routes = sorted(routes, key=lambda r: (len(r), r))
    return f"route{'s' if len(routes) > 1 else ''} {', '.join(routes)}"


def weekday_names(ws) -> str:
    ws = sorted(ws)
    if ws == [0, 1, 2, 3, 4]:
        return "Mon-Fri"
    if ws == list(range(7)):
        return "any day"
    return "/".join(WEEKDAYS[w] for w in ws)


def school_return(gap_start: dt.date) -> dt.date:
    """Earliest likely first day of term after a school holiday that starts on gap_start."""
    if gap_start.month in (7, 8):
        d = max(gap_start, dt.date(gap_start.year, 9, 1))
    else:
        d = gap_start + dt.timedelta(days=SCHOOL_HOLIDAY_DAYS)
    while d.weekday() >= 5 or holiday(d):
        d += DAY
    return d


def look_ahead(db: sqlite3.Connection, start: dt.date, days: int,
               previous: sqlite3.Connection | None = None) -> LookAhead:
    tt = Timetable(db)
    leftover = tt.leftover_christmas_services()
    window_end = start + dt.timedelta(days=days - 1)
    scan_end = window_end
    result = LookAhead(start, window_end, [])
    if tt.last_day:
        cap = start + dt.timedelta(days=MAX_SCAN_DAYS)
        scan_end = max(window_end, min(tt.last_day, cap))
        if tt.last_day > cap:
            result.notes.append(f"Only checked to {fmt(cap)}; the data runs to {fmt(tt.last_day)}.")
    scan = []
    d = start
    while d <= scan_end:
        scan.append(tt.day(d, leftover))
        d += DAY
    by_day = {r["day"]: r for r in scan}
    nocs = tt.nocs

    # Days before the build date, from the build being replaced: only used as evidence that a
    # route was running (vanishing routes) and for the Boxing Day / New Year's Day comparison.
    history: dict[dt.date, dict] = {}
    if previous is not None:
        ptt = Timetable(previous)
        pleft = ptt.leftover_christmas_services()
        d = start - dt.timedelta(days=HISTORY_DAYS)
        while d < start:
            history[d] = ptt.day(d, pleft)
            d += DAY
    else:
        result.notes.append("No --previous build given: a route that stopped running before "
                            f"{fmt(start)} can't be noticed.")

    # Usual level per operator and weekday: the median over ordinary days in the window (over the
    # whole scan if the window is too short to have one).
    # Near-empty and extra-service days are judged against the higher of that and the first two such days,
    # so that data running out part-way through the window (the median then being 0) still shows up, and
    # a timetable short of trips later in the window doesn't make today's full service look like too much.
    # Holidays are compared with a Sunday: the lower of the usual and the first two Sundays, so that a
    # timetable with duplicated Sundays later on doesn't raise the bar.
    usual: dict[str, dict[int, float]] = {n: {} for n in nocs}
    early: dict[str, dict[int, float]] = {n: {} for n in nocs}
    sundays: dict[str, float | None] = {n: None for n in nocs}
    for noc in nocs:
        for w in range(7):
            for pool in (scan[:days], scan):
                vals = [r["trips"][noc] for r in pool if r["day"].weekday() == w and not holiday(r["day"])]
                if vals:
                    usual[noc][w] = statistics.median(vals)
                    early[noc][w] = max([usual[noc][w]] + vals[:2])
                    if w == 6:
                        sundays[noc] = min(usual[noc][w], statistics.median(vals[:2]))
                    break
            else:
                result.notes.append(f"{noc}: no ordinary {WEEKDAYS[w]} in the data, so {WEEKDAYS[w]}s "
                                    "aren't compared with a usual level.")

    # Where each operator's data ends: beyond the window, the first week (Mon-Sun) from which every week
    # has under half the usual service. Checking past it would only repeat that the data has ended.
    # Whole weeks, because an operator's data rarely ends on every day of the week at once.
    for noc in nocs:
        weeks: dict[dt.date, list[float]] = defaultdict(lambda: [0.0, 0.0])
        for r in scan:
            u = usual[noc].get(r["day"].weekday())
            if r["day"] > window_end and not holiday(r["day"]) and u:
                wk = weeks[r["day"] - dt.timedelta(days=r["day"].weekday())]
                wk[0] += r["trips"][noc]
                wk[1] += u
        horizon = scan_end
        for monday in sorted(weeks, reverse=True):
            got, want = weeks[monday]
            if got >= HORIZON_SHARE * want or monday <= window_end:
                break
            horizon = monday - DAY
        # ... and back from the end of that week to the last day that still had half its usual service.
        while horizon < scan_end and horizon > window_end:
            r = by_day[horizon]
            u = usual[noc].get(horizon.weekday())
            if holiday(horizon) or not u or r["trips"][noc] >= HORIZON_SHARE * u:
                break
            horizon -= DAY
        result.horizon[noc] = horizon
        if horizon < scan_end:
            result.notes.append(f"{noc}: the data thins out after {fmt(horizon)} (under half the usual "
                                "service in every later week, probably the end of what's published); "
                                "later days aren't checked.")

    findings: list[Finding] = []

    def add(day, noc, kind, text):
        findings.append(Finding(day, noc, kind, text))

    for noc in nocs:
        if not any(r["trips"][noc] for r in scan[:days]):
            ends = f" (the data ends on {fmt(tt.last_day)})" if tt.last_day else ""
            add(start, noc, "none", f"no trips at all in the next {days} days{ends}")

    for noc in nocs:
        sunday = sundays[noc]
        for r in scan:
            day = r["day"]
            if day > result.horizon[noc]:
                break
            n, hol = r["trips"][noc], holiday(day)
            u = usual[noc].get(day.weekday())
            d = r["dups"][noc]
            if d > max(20, DUPLICATE_SHARE * n):
                add(day, noc, "dups", f"{d} duplicated journeys")
            if not hol:
                if u is not None and n < EMPTY_SHARE * early[noc][day.weekday()]:
                    add(day, noc, "empty", f"only {n} trips (usually about {early[noc][day.weekday()]:.0f})")
                elif u and n > EXCESS_SHARE * early[noc][day.weekday()] and n - u >= EXCESS_MIN:
                    add(day, noc, "excess", f"{n} trips, usually about {u:.0f}: extra service")
                continue
            kind, name = hol
            if kind in ("boxing", "newyear"):
                other = (dt.date(day.year + 1, 1, 1) if kind == "boxing" else dt.date(day.year - 1, 12, 26))
                other_name = "New Year's Day" if kind == "boxing" else "Boxing Day"
                o = by_day.get(other) or history.get(other)
                if o is None:
                    result.notes.append(f"{fmt(day)} ({name}): {other_name} isn't in the data, so {noc}'s "
                                        "service can't be compared with it.")
                elif (o["trips"][noc] >= min(BOXING_NEW_YEAR_REAL * (sunday or 1e9), BOXING_NEW_YEAR_REAL_TRIPS)
                      and n < EMPTY_SHARE * o["trips"][noc]):
                    add(day, noc, "holiday", f"only {n} trips on {name}, but {o['trips'][noc]} on {other_name} "
                                             f"({fmt(other)})")
            elif kind == "bank":
                if sunday and n < HOLIDAY_MIN_SUNDAY_SHARE * sunday:
                    add(day, noc, "holiday", f"only {n} trips on {name} (a Sunday has about {sunday:.0f}); "
                                             "the holiday timetable may not be published yet")
            if u and n >= 0.5 * u:
                # Is this just an ordinary weekday? Compare journeys with the nearest ordinary same weekday.
                near = [day + dt.timedelta(days=k) for k in (-7, 7, -14, 14, -21, 21)]
                near = [c for c in near if c in by_day and not holiday(c)][:2]
                if near:
                    mine = tt.journeys(day, noc)
                    sims = {c: similarity(mine, tt.journeys(c, noc)) for c in near}
                    best = max(sims, key=sims.get)
                    s = sims[best]
                    if s >= HOLIDAY_SAME_AS_WEEKDAY:
                        others = [f"{hn} {by_day[h]['trips'][noc]}"
                                  for y in (day.year - 1, day.year, day.year + 1)
                                  for h, (k, hn) in sorted(bank_holidays(y).items())
                                  if k == "bank" and h != day and h in by_day and h <= result.horizon[noc]
                                  and h.weekday() < 5]
                        add(day, noc, "holiday",
                            f"{name} has {n} trips, {s:.0%} the same as an ordinary {day:%A} ({fmt(best)}); "
                            "bank holidays normally have a Sunday or Saturday service, so the holiday is "
                            "probably missing from the data" + (f" (other weekday bank holidays: "
                                                                f"{', '.join(others)})" if others else ""))

        findings.extend(vanishing_routes(noc, scan, history, result.horizon[noc]))
        findings.extend(christmas_leftovers(noc, scan, result.horizon[noc], leftover, tt))

    if any(day.month == 12 and day.day == 25 for day in by_day):
        result.notes.append("Christmas Day isn't checked for missing service: no service is normal.")

    rows = []
    for r in scan[:days]:
        rows.append({"day": r["day"], "trips": {n: r["trips"][n] for n in nocs},
                     "dups": {n: r["dups"][n] for n in nocs}, "holiday": (holiday(r["day"]) or (None, None))[1],
                     "problems": []})
    for f in sorted(findings, key=lambda f: (f.day, f.noc)):
        if f.day <= window_end:
            rows[(f.day - start).days]["problems"].append(f"{f.noc}: {f.text}")
        else:
            result.warnings.append(f)
    result.rows = rows
    return result


def vanishing_routes(noc: str, scan: list[dict], history: dict, horizon: dt.date) -> list[Finding]:
    """Routes that run on a weekday and then never again on that weekday before `horizon`."""
    days = [r for r in list(history.values()) + scan if not holiday(r["day"]) and r["day"] <= horizon]
    if not days:
        return []
    first_scan_day = scan[0]["day"]
    routes = {r for d in days for (o, r) in d["routes"] if o == noc}
    groups: dict[tuple, list] = defaultdict(list)
    for route in routes:
        key = (noc, route)
        # Trips from a leftover Christmas timetable don't count as the route running (reported separately).
        count = [(d["day"], d["routes"][key] - d["left"][key]) for d in days]
        ran = [day for day, c in count if c > 0]
        if not ran:
            continue
        weekend = any(day.weekday() >= 5 for day in ran)
        school = not weekend and (max(c for _, c in count) <= SCHOOL_MAX_TRIPS or resumed_gap(count))
        records = []  # (flag day, weekday, last run, gap start)
        for w in range(7):
            on_w = [(day, c) for day, c in count if day.weekday() == w]
            ran_w = [day for day, c in on_w if c > 0]
            if not ran_w:
                continue
            last = ran_w[-1]
            gap = [day for day, _ in on_w if day > last]  # may start before the build date (from --previous)
            gap_ahead = [day for day in gap if day >= first_scan_day]
            if not gap_ahead:
                continue
            # Established: ran on two of these weekdays, or (Mon-Fri) on four weekdays over two weeks or more,
            # before the gap. Otherwise it's a one-off, not a timetable that has stopped.
            same_class = [day for day in ran if day < gap[0] and (day.weekday() < 5) == (w < 5)
                          and (w < 5 or day.weekday() == w)]
            weeks = {day.isocalendar()[:2] for day in same_class}
            if len(ran_w) < 2 and (len(same_class) < 4 or len(weeks) < 2):
                continue
            flag = school_return(gap[0]) if school else gap_ahead[0]
            if flag < first_scan_day:
                flag = gap_ahead[0]
            # Over Christmas many routes stop or change, so a gap that starts then is flagged from the first
            # such weekday after it.
            while christmas_period(flag):
                flag += dt.timedelta(days=7)
            while holiday(flag):
                flag += dt.timedelta(days=7)
            # Flag only when the route is missing on two of these weekdays before the data ends; a single one
            # at the very end is more likely the edge of the published data.
            if flag + dt.timedelta(days=7) <= horizon:
                records.append((flag, w, last, gap[0]))
        if not records:
            continue
        season = dt.date(ran[0].year - (ran[0].month == 1), 12, 19)
        if all(christmas_period(day) for day in ran) and days[0]["day"] < season:
            # It ran only over Christmas, and the data shows it didn't run before: a Christmas-only route,
            # which isn't expected to carry on. (If the data starts at Christmas, we can't tell.)
            continue
        last_run = ran[-1]
        if last_run < min(f for f, *_ in records):  # nothing at all after this
            flag = min(f for f, *_ in records)
            groups[("dead", flag, school, horizon)].append((route, last_run))
            continue
        records.sort()
        while records:
            first = records[0][0]
            cluster = [x for x in records if x[0] < first + dt.timedelta(days=7)]
            records = [x for x in records if x not in cluster]
            ws = frozenset(w for _, w, _, _ in cluster)
            groups[("days", first, school, horizon, ws)].append((route, max(x[2] for x in cluster)))
    out = []
    for key, items in groups.items():
        kind, flag, school, horizon = key[:4]
        names = route_names(r for r, _ in items)
        lasts = sorted({l for _, l in items})
        last = fmt(lasts[0]) if len(lasts) == 1 else f"between {fmt(lasts[0])} and {fmt(lasts[-1])}"
        what = "school " if school else ""
        if kind == "dead":
            text = f"no trips at all on {what}{names} from {fmt(flag)} (last ran {last})"
        else:
            text = f"no {weekday_names(key[4])} trips on {what}{names} from {fmt(flag)} (last ran {last})"
        text += f" up to {fmt(horizon)}, the end of the data checked"
        if school:
            text += "; flagged from the likely start of term"
        out.append(Finding(flag, noc, "route", text))
    return out


def resumed_gap(count: list[tuple[dt.date, int]]) -> bool:
    """Does the route stop for 3+ of its usual weekdays in a row and then run again (a school holiday)?"""
    ws = {day.weekday() for day, c in count if c > 0}
    seq = [c for day, c in count if day.weekday() in ws]
    run, seen_gap = 0, False
    for c in seq:
        if c == 0:
            run += 1
        else:
            if run >= 3:
                seen_gap = True
            run = 0
    return seen_gap


def christmas_leftovers(noc: str, scan: list[dict], horizon: dt.date, leftover: dict,
                        tt: Timetable) -> list[Finding]:
    """Routes running after Christmas on trips from leftover Christmas timetable versions."""
    hits: dict[str, list] = defaultdict(list)
    for r in scan:
        day = r["day"]
        if day > horizon or holiday(day) or christmas_period(day):
            continue
        for (o, route), n in r["left"].items():
            if o == noc and n:
                hits[route].append((day, n))
    groups = defaultdict(list)
    for route, ds in hits.items():
        key = (ds[0][0], ds[-1][0], frozenset(d.weekday() for d, _ in ds), len(ds))
        groups[key].append((route, max(n for _, n in ds)))
    out = []
    for (first, last, ws, n_days), items in groups.items():
        per_day = sum(n for _, n in items)
        since = sorted({f for sid, f in leftover.items() for r, _ in items
                        if (noc, r) in tt.per_route[sid] and tt.runs(sid, first)})
        out.append(Finding(first, noc, "leftover",
                           f"{route_names(r for r, _ in items)} have trips on {n_days} "
                           f"day{'s' if n_days > 1 else ''} ({weekday_names(ws)}) "
                           f"from {fmt(first)} to {fmt(last)}, up to {per_day} a day, from a Christmas timetable "
                           f"version (starting {', '.join(fmt(d) for d in since)}) that doesn't run on any "
                           "ordinary day over Christmas: probably a Christmas-only timetable left running"))
    return out


# --- report ------------------------------------------------------------------

def group_warnings(warnings: list[Finding]) -> list[tuple[dt.date, dt.date, str]]:
    """(first day, last day, text): repeated daily findings of one kind are folded into one line."""
    out, runs = [], defaultdict(list)
    for f in warnings:
        if f.kind in DAILY_KINDS:
            runs[(f.noc, f.kind)].append(f)
        else:
            out.append((f.day, f.day, f"{f.noc}: {f.text}"))
    for (noc, kind), fs in runs.items():
        chunk = [fs[0]]
        for f in fs[1:] + [None]:
            if f is not None and (f.day - chunk[-1].day).days <= 7:
                chunk.append(f)
                continue
            if len(chunk) == 1:
                out.append((chunk[0].day, chunk[0].day, f"{noc}: {chunk[0].text}"))
            else:
                out.append((chunk[0].day, chunk[-1].day,
                            f"{noc}: {len(chunk)} days like this, e.g. {fmt(chunk[0].day)}: {chunk[0].text}"))
            if f is not None:
                chunk = [f]
    return sorted(out)


def report(res: LookAhead, meta: dict) -> str:
    rows = res.rows
    nocs = list(rows[0]["trips"]) if rows else []
    bad = [r for r in rows if r["problems"]]
    warn = group_warnings(res.warnings)
    lines = [f"## Timetable look-ahead: {len(bad)} problem day(s) in the next {len(rows)} days"
             + (f", {len(warn)} warning(s) further ahead" if warn else ""), "",
             f"Built for {meta.get('built_for')} from BODS feed {meta.get('feed_version')}. "
             f"Calendar fixes applied: {meta.get('calendar_fixes', 'n/a')}.", ""]
    if meta.get("calendar_warnings") and meta["calendar_warnings"] != "none":
        lines += [f"**Calendar warnings from the build:** {meta['calendar_warnings']}", ""]
    if bad:
        lines += ["### Problems", ""]
        lines += [f"- **{r['day']:%a %d %b %Y}**: " + "; ".join(r["problems"]) for r in bad]
        lines.append("")
    if warn:
        ends = ", ".join(f"{n} to {fmt(h)}" for n, h in res.horizon.items())
        lines += [f"### Warnings: more than {len(rows)} days ahead (checked {ends})", "",
                  "Not failing the build: operators usually publish their next timetables nearer the time. "
                  f"Each becomes a problem once it is within {len(rows)} days.", ""]
        for a, b, text in warn:
            when = f"{a:%a %d %b %Y}" if a == b else f"{a:%a %d %b %Y} – {b:%a %d %b %Y}"
            lines.append(f"- **{when}**: {text}")
        lines.append("")
    if res.notes:
        lines += ["### Not checked", ""] + [f"- {n}" for n in dict.fromkeys(res.notes)] + [""]
    lines += ["### Trips per day", "",
              "| Day | " + " | ".join(f"{n} trips (dupes)" for n in nocs) + " | |",
              "|---|" + "---|" * len(nocs) + "---|"]
    for r in rows:
        cells = [f"{r['trips'][n]} ({r['dups'][n]})" for n in nocs]
        name = f" ({r['holiday']})" if r["holiday"] else ""
        lines.append(f"| {r['day']:%a %d %b}{name} | " + " | ".join(cells) + f" | {'⚠️' if r['problems'] else ''} |")
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("db")
    p.add_argument("--days", type=int, default=42, help="days ahead in which findings are problems (default 42)")
    p.add_argument("--start", help="YYYY-MM-DD (default: the database's built_for date)")
    p.add_argument("--previous", help="the build this one replaces, to see routes that stopped just before it")
    p.add_argument("--github", action="store_true")
    p.add_argument("--strict", action="store_true")
    a = p.parse_args(argv)

    db = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
    prev = sqlite3.connect(f"file:{a.previous}?mode=ro", uri=True) if a.previous else None
    meta = dict(db.execute("SELECT key, value FROM meta"))
    start = dt.date.fromisoformat(a.start or meta["built_for"])
    res = look_ahead(db, start, a.days, prev)
    text = report(res, meta)
    print(text)
    if a.github:
        if path := os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(path, "a") as f:
                f.write(text)
        if path := os.environ.get("GITHUB_OUTPUT"):
            with open(path, "a") as f:
                f.write(f"problems={'true' if res.problems else 'false'}\n")
                f.write(f"warnings={'true' if res.warnings else 'false'}\n")
    return 1 if (a.strict and res.problems) else 0


if __name__ == "__main__":
    sys.exit(main())
