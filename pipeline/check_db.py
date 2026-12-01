#!/usr/bin/env python3
"""Look ahead through a built timetable for days the app would get wrong.

For each operator and each day from the build date onwards it counts the trips
that run, using the same rules as the app, and flags:
  * near-empty days: under 20% of that operator's usual trips for the weekday
    (Christmas Day, Boxing Day and New Year's Day are expected to be quiet);
  * duplicated journeys: the same route pattern scheduled to start at the same
    time more than once, which shows up in the app as repeated departures;
  * vanishing routes: a route with 10+ trips on a weekday in the first week that
    has none on that weekday later (outside 19 Dec - 3 Jan, when school and
    university routes stop as normal). Usually an operator's next timetable
    isn't published yet.

Usage:
    python check_db.py sheffield.sqlite [--days 42] [--github] [--strict]

--github writes a table to $GITHUB_STEP_SUMMARY and `problems=true|false` to
$GITHUB_OUTPUT. --strict exits with status 1 when anything is flagged.
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import sqlite3
import statistics
import sys
from collections import Counter, defaultdict

QUIET_DAYS = {(12, 25), (12, 26), (1, 1)}  # (month, day): little or no service is normal
EMPTY_SHARE = 0.20
DUPLICATE_SHARE = 0.02
ROUTE_MIN_TRIPS = 10  # a route this busy on a weekday shouldn't vanish on the same weekday later


def ymd(d: dt.date) -> int:
    return int(d.strftime("%Y%m%d"))


def look_ahead(db: sqlite3.Connection, start: dt.date, days: int) -> list[dict]:
    services = {sid: (bits, sd, ed) for sid, bits, sd, ed in
                db.execute("SELECT id, days, start_date, end_date FROM services")}
    exc = defaultdict(dict)
    for sid, d, t in db.execute("SELECT service_id, date, type FROM service_exceptions"):
        exc[sid][d] = t
    by_service = defaultdict(list)  # service -> [(noc, pattern, start_time, route)]
    for sid, noc, pid, st, route in db.execute("""
            SELECT t.service_id, a.noc, t.pattern_id, t.start_time, r.short_name FROM trips t
            JOIN patterns p ON p.id = t.pattern_id JOIN routes r ON r.id = p.route_id
            JOIN agencies a ON a.id = r.agency_id"""):
        by_service[sid].append((noc, pid, st, route))
    nocs = sorted({noc for rows in by_service.values() for noc, *_ in rows})

    def runs(sid: int, day: dt.date) -> bool:  # same rule as the app's departures query
        t = exc[sid].get(ymd(day))
        if t is not None:
            return t == 1
        bits, sd, ed = services[sid]
        return bool(bits & (1 << day.weekday())) and sd <= ymd(day) <= ed

    out = []
    for k in range(days):
        day = start + dt.timedelta(days=k)
        trips, dups, per_route = Counter(), Counter(), Counter()
        seen = Counter()
        for sid, rows in by_service.items():
            if runs(sid, day):
                for noc, pid, st, route in rows:
                    trips[noc] += 1
                    per_route[(noc, route)] += 1
                    seen[(noc, pid, st)] += 1
        for (noc, _, _), n in seen.items():
            if n > 1:
                dups[noc] += n - 1
        out.append({"day": day, "trips": {n: trips[n] for n in nocs}, "dups": {n: dups[n] for n in nocs},
                    "routes": per_route})

    # A route's usual level per weekday: the first week of the window (outside the Christmas fortnight,
    # when school and university routes stop as normal).
    def christmas(d: dt.date) -> bool:
        return (d.month == 12 and d.day >= 19) or (d.month == 1 and d.day <= 3)
    usual_route = {}
    for row in out[:7]:
        if not christmas(row["day"]):
            usual_route[row["day"].weekday()] = row["routes"]

    # Usual level: median for the same weekday over the window, ignoring the quiet days.
    for row in out:
        usual = {}
        for noc in nocs:
            same = [r["trips"][noc] for r in out if r["day"].weekday() == row["day"].weekday()
                    and (r["day"].month, r["day"].day) not in QUIET_DAYS]
            usual[noc] = statistics.median(same) if same else 0
        problems = []
        quiet = (row["day"].month, row["day"].day) in QUIET_DAYS
        for noc in nocs:
            n, u = row["trips"][noc], usual[noc]
            if not quiet and u and n < EMPTY_SHARE * u:
                problems.append(f"{noc}: only {n} trips (usually about {u:.0f})")
            d = row["dups"][noc]
            if d > max(20, DUPLICATE_SHARE * n):
                problems.append(f"{noc}: {d} duplicated journeys")
            if not quiet and not christmas(row["day"]):
                base = usual_route.get(row["day"].weekday(), {})
                gone = sorted((r for (o, r), c in base.items()
                               if o == noc and c >= ROUTE_MIN_TRIPS and row["routes"][(o, r)] == 0),
                              key=lambda r: (len(r), r))
                if gone:
                    problems.append(f"{noc}: no trips on route{'s' if len(gone) > 1 else ''} {', '.join(gone)}")
        row["usual"], row["problems"] = usual, problems
    return out


def report(rows: list[dict], meta: dict) -> str:
    nocs = list(rows[0]["trips"]) if rows else []
    bad = [r for r in rows if r["problems"]]
    lines = [f"## Timetable look-ahead: {len(bad)} problem day(s) in the next {len(rows)} days", "",
             f"Built for {meta.get('built_for')} from BODS feed {meta.get('feed_version')}. "
             f"Calendar fixes applied: {meta.get('calendar_fixes', 'n/a')}.", ""]
    if bad:
        lines += ["### Problems", ""]
        lines += [f"- **{r['day']:%a %d %b %Y}**: " + "; ".join(r["problems"]) for r in bad]
        lines.append("")
    lines += ["### Trips per day", "",
              "| Day | " + " | ".join(f"{n} trips (dupes)" for n in nocs) + " | |",
              "|---|" + "---|" * len(nocs) + "---|"]
    for r in rows:
        cells = [f"{r['trips'][n]} ({r['dups'][n]})" for n in nocs]
        lines.append(f"| {r['day']:%a %d %b} | " + " | ".join(cells) + f" | {'⚠️' if r['problems'] else ''} |")
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("db")
    p.add_argument("--days", type=int, default=42)
    p.add_argument("--start", help="YYYY-MM-DD (default: the database's built_for date)")
    p.add_argument("--github", action="store_true")
    p.add_argument("--strict", action="store_true")
    a = p.parse_args(argv)

    db = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
    meta = dict(db.execute("SELECT key, value FROM meta"))
    start = dt.date.fromisoformat(a.start or meta["built_for"])
    rows = look_ahead(db, start, a.days)
    text = report(rows, meta)
    print(text)
    problems = any(r["problems"] for r in rows)
    if a.github:
        if path := os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(path, "a") as f:
                f.write(text)
        if path := os.environ.get("GITHUB_OUTPUT"):
            with open(path, "a") as f:
                f.write(f"problems={'true' if problems else 'false'}\n")
    return 1 if (a.strict and problems) else 0


if __name__ == "__main__":
    sys.exit(main())
