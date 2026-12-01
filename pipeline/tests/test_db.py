"""Sanity checks on a built timetable database.

Run with:  TIMETABLE_DB=path/to/sheffield.sqlite pytest pipeline/tests
The geometry unit tests run without a database.
"""
import datetime as dt
import math
import os
import sqlite3
import struct
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_db import (date_list_caps, fix_bods_calendar, project_stops, shift, simplify,  # noqa: E402
                      version_end_caps)
from check_db import bank_holidays, easter, holiday, look_ahead, report  # noqa: E402
from check_db import main as check_main  # noqa: E402

DB_PATH = os.environ.get("TIMETABLE_DB")
needs_db = pytest.mark.skipif(not DB_PATH, reason="set TIMETABLE_DB to a built database")

DEPARTURES_SQL = """
SELECT r.short_name, a.noc, t.headsign, t.start_time + o.dep AS dep
FROM pattern_stops ps
JOIN patterns p ON p.id = ps.pattern_id
JOIN routes r ON r.id = p.route_id
JOIN agencies a ON a.id = r.agency_id
JOIN trips t ON t.pattern_id = ps.pattern_id
JOIN timing_offsets o ON o.timing_id = t.timing_id AND o.idx = ps.idx
JOIN services sv ON sv.id = t.service_id
LEFT JOIN service_exceptions e ON e.service_id = sv.id AND e.date = :date
WHERE ps.stop_id = :stop AND ps.pickup != 1
  AND t.start_time + o.dep BETWEEN :start AND :end
  AND (e.type = 1 OR (e.type IS NULL AND sv.days & (1 << :dow)
       AND :date BETWEEN sv.start_date AND sv.end_date))
ORDER BY dep
"""


# --- geometry (no database needed) -----------------------------------------

def test_simplify_keeps_endpoints_and_drops_collinear_points():
    line = [(53.38, -1.47 + i * 1e-4) for i in range(50)]
    assert simplify(line, 4.0) == [line[0], line[-1]]


def test_projection_handles_out_and_back_route():
    # East along a road, then back west along the same road.
    east = [(53.38, -1.50 + i * 0.001) for i in range(21)]
    shape = east + east[::-1][1:]
    # Three stops on the way out, three on the way back along the same road.
    stops = [east[2], east[10], east[18], east[16], east[8], east[2]]
    d = project_stops(shape, stops)
    unit = 0.001 * 111_320 * math.cos(math.radians(53.38))  # metres between shape points
    expected = [2, 10, 18, 24, 32, 38]  # return-leg stops must land on the return leg
    assert d == pytest.approx([e * unit for e in expected], abs=1.0)


# --- BODS calendar corrections (no database needed) -------------------------

def _weekdays(start: str, end: str) -> list[int]:
    d, out = dt.date.fromisoformat(start), []
    while d <= dt.date.fromisoformat(end):
        if d.weekday() < 5:
            out.append(int(d.strftime("%Y%m%d")))
        d += dt.timedelta(days=1)
    return out


def _bugged_feed(n_regular: int = 60):
    """A small feed shaped like BODS Yorkshire 2026-11-27: regular services carry the
    bank holidays plus a bogus removal on 1 Dec (their 'not on New Year's Eve')."""
    cal, exc = {}, {}
    holidays = [20261224, 20261225, 20261226, 20261228, 20270101]
    for i in range(n_regular):
        cal[f"reg{i}"] = {"start_date": "20261127", "end_date": "20270827"}
        exc[f"reg{i}"] = {d: 2 for d in [20261201, *holidays]}
    return cal, exc


def test_shift_crosses_month_and_year_ends():
    assert shift(20261201, -1) == 20261130
    assert shift(20270101, -1) == 20261231
    assert shift(20261224, 7) == 20261231


def test_bogus_1_dec_removal_is_deleted_from_calendar_services():
    cal, exc = _bugged_feed()
    changes, notes = fix_bods_calendar(cal, exc)
    assert 20261201 not in exc["reg0"]
    assert exc["reg0"][20261231] == 2  # New Year's Eve now follows Christmas Eve
    assert any("bug detected" in n for n in notes)


def test_date_list_service_gets_its_1_dec_run_back():
    cal, exc = _bugged_feed()
    school = {d: 1 for d in _weekdays("2026-11-27", "2026-12-18")}
    school[20261201] = 2  # the bogus removal replaced the real "runs" row
    exc["school"] = school  # no calendar row: a date list
    fix_bods_calendar(cal, exc)
    assert exc["school"][20261201] == 1


def test_genuine_patterns_are_kept():
    cal, exc = _bugged_feed()
    # removed every Tuesday (a genuine weekly pattern)
    cal["tues_off"] = {"start_date": "20261127", "end_date": "20270827"}
    exc["tues_off"] = {20261201: 2, 20261208: 2, 20261215: 2}
    # school-holiday-only service: removed on every school day
    cal["hols"] = {"start_date": "20261127", "end_date": "20270827"}
    exc["hols"] = {d: 2 for d in _weekdays("2026-11-27", "2026-12-18")}
    # coach that runs on a few listed consecutive dates
    exc["coach"] = {20261130: 1, 20261201: 1, 20261202: 1}
    fix_bods_calendar(cal, exc)
    assert exc["tues_off"][20261201] == 2
    assert exc["hols"][20261201] == 2
    assert exc["coach"][20261201] == 1


def test_new_years_eve_copies_christmas_eve_without_overwriting():
    cal, exc = _bugged_feed()
    exc["nye_special"] = {20261224: 1}       # holiday-only journeys on Christmas Eve (and NYE)
    exc["has_nye"] = {20261224: 2, 20261231: 1}  # an explicit 31 Dec row wins
    fix_bods_calendar(cal, exc)
    assert exc["nye_special"][20261231] == 1
    assert exc["has_nye"][20261231] == 1


def test_no_change_when_the_feed_looks_normal():
    cal, exc = _bugged_feed(n_regular=5)  # too few one-off 1 Dec exceptions to be the bug
    for i in range(40):
        cal[f"ok{i}"] = {"start_date": "20261127", "end_date": "20270827"}
        exc[f"ok{i}"] = {20261224: 2, 20261231: 2}  # New Year's Eve converted correctly
    before = {k: dict(v) for k, v in exc.items()}
    changes, _ = fix_bods_calendar(cal, exc)
    assert changes == [] and exc == before


def test_look_ahead_flags_empty_days_and_duplicates():
    db = sqlite3.connect(":memory:")
    db.executescript("""
        CREATE TABLE services (id INTEGER PRIMARY KEY, days INTEGER, start_date INTEGER, end_date INTEGER);
        CREATE TABLE service_exceptions (service_id INTEGER, date INTEGER, type INTEGER);
        CREATE TABLE agencies (id INTEGER PRIMARY KEY, noc TEXT);
        CREATE TABLE routes (id INTEGER PRIMARY KEY, agency_id INTEGER, short_name TEXT);
        CREATE TABLE patterns (id INTEGER PRIMARY KEY, route_id INTEGER);
        CREATE TABLE trips (id INTEGER PRIMARY KEY, pattern_id INTEGER, service_id INTEGER, start_time INTEGER);
        INSERT INTO agencies VALUES (1, 'FSYO');
        INSERT INTO routes VALUES (1, 1, '52'), (2, 1, '7');
        INSERT INTO patterns VALUES (1, 1), (2, 2);
        INSERT INTO services VALUES (1, 127, 20261101, 20270101), (2, 127, 20261215, 20270101),
                                    (3, 127, 20261101, 20261207);  -- route 7's timetable ends early
        INSERT INTO service_exceptions VALUES (1, 20261208, 2);
    """)
    # service 1: a bus every 30 minutes; service 2 (from 15 Dec) repeats exactly the same journeys
    db.executemany("INSERT INTO trips (pattern_id, service_id, start_time) VALUES (1, ?, ?)",
                   [(s, 6 * 3600 + 1800 * k) for s in (1, 2) for k in range(34)])
    db.executemany("INSERT INTO trips (pattern_id, service_id, start_time) VALUES (2, 3, ?)",
                   [(7 * 3600 + 3600 * k,) for k in range(12)])
    rows = {r["day"]: r for r in look_ahead(db, dt.date(2026, 12, 1), 21).rows}
    assert rows[dt.date(2026, 12, 8)]["problems"][0].startswith("FSYO: only 0 trips")
    assert any("duplicated" in p for p in rows[dt.date(2026, 12, 15)]["problems"])
    assert rows[dt.date(2026, 12, 2)]["problems"] == []
    # Route 7 is reported once, on the first day it's missing, not again every day after.
    assert any(p.startswith("FSYO: no trips at all on route 7 from Tue 8 Dec 2026")
               for p in rows[dt.date(2026, 12, 8)]["problems"])
    assert rows[dt.date(2026, 12, 10)]["problems"] == []


# --- look-ahead rules on small synthetic timetables ---------------------------

MON_FRI, SAT, SUN, DAILY = 0b0011111, 0b0100000, 0b1000000, 0b1111111


class _Feed:
    """A tiny timetable database in the app's schema (only the tables check_db reads)."""

    def __init__(self, path=":memory:", built_for="2026-12-01"):
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE services (id INTEGER PRIMARY KEY, days INTEGER, start_date INTEGER, end_date INTEGER);
            CREATE TABLE service_exceptions (service_id INTEGER, date INTEGER, type INTEGER);
            CREATE TABLE agencies (id INTEGER PRIMARY KEY, noc TEXT);
            CREATE TABLE routes (id INTEGER PRIMARY KEY, agency_id INTEGER, short_name TEXT);
            CREATE TABLE patterns (id INTEGER PRIMARY KEY, route_id INTEGER);
            CREATE TABLE trips (id INTEGER PRIMARY KEY, pattern_id INTEGER, service_id INTEGER,
                                start_time INTEGER);
        """)
        self.db.executemany("INSERT INTO meta VALUES (?, ?)", [("built_for", built_for), ("feed_version", "test")])
        self.patterns, self.next_service = {}, 1

    def service(self, days, start, end, adds=(), removes=()):
        sid = self.next_service
        self.next_service += 1
        self.db.execute("INSERT INTO services VALUES (?, ?, ?, ?)", (sid, days, start, end))
        self.db.executemany("INSERT INTO service_exceptions VALUES (?, ?, ?)",
                            [(sid, d, 1) for d in adds] + [(sid, d, 2) for d in removes])
        return sid

    def trips(self, noc, route, sid, n, first=6 * 3600, step=1800):
        if (noc, route) not in self.patterns:
            agency = self.db.execute("SELECT id FROM agencies WHERE noc = ?", (noc,)).fetchone()
            agency = agency[0] if agency else self.db.execute("INSERT INTO agencies (noc) VALUES (?)", (noc,)).lastrowid
            rid = self.db.execute("INSERT INTO routes (agency_id, short_name) VALUES (?, ?)", (agency, route)).lastrowid
            self.patterns[(noc, route)] = self.db.execute("INSERT INTO patterns (route_id) VALUES (?)",
                                                          (rid,)).lastrowid
        self.db.executemany("INSERT INTO trips (pattern_id, service_id, start_time) VALUES (?, ?, ?)",
                            [(self.patterns[(noc, route)], sid, first + step * k) for k in range(n)])

    def background(self, noc="FSYO", end=20270930, route="52"):
        """A busy route running every day, with a Sunday service on bank holidays (none on Christmas Day),
        so the operator has a normal level of service."""
        hols = [int(d.strftime("%Y%m%d")) for y in (2026, 2027) for d in bank_holidays(y)]
        self.trips(noc, route, self.service(MON_FRI | SAT, 20261101, end, removes=hols), 60)
        sunday = [h for h in hols if h % 10000 != 1225]
        self.trips(noc, route, self.service(SUN, 20261101, end, adds=sunday, removes=[20261225]), 30,
                   first=8 * 3600)


def _dates(start, end, days=MON_FRI, skip=()):
    out, d = [], dt.date.fromisoformat(start)
    while d <= dt.date.fromisoformat(end):
        if days & (1 << d.weekday()) and d.isoformat() not in skip:
            out.append(int(d.strftime("%Y%m%d")))
        d += dt.timedelta(days=1)
    return out


def _all_findings(res):
    return ([(r["day"], p) for r in res.rows for p in r["problems"]] +
            [(f.day, f"{f.noc}: {f.text}") for f in res.warnings])


def test_bank_holidays_with_substitutes_and_easter():
    h = lambda y: {d.isoformat(): name for d, (_, name) in bank_holidays(y).items()}  # noqa: E731
    assert easter(2024) == dt.date(2024, 3, 31) and easter(2025) == dt.date(2025, 4, 20)
    assert easter(2027) == dt.date(2027, 3, 28) and easter(2038) == dt.date(2038, 4, 25)
    y26, y27, y28 = h(2026), h(2027), h(2028)
    assert y26["2026-12-28"] == "Boxing Day (substitute)"          # 26 Dec 2026 is a Saturday
    assert "2026-12-27" not in y26
    assert y27["2027-12-27"] == "Christmas Day (substitute)" and y27["2027-12-28"] == "Boxing Day (substitute)"
    assert y28["2028-01-03"] == "New Year's Day (substitute)"      # 1 Jan 2028 is a Saturday
    assert y27["2027-03-26"] == "Good Friday" and y27["2027-03-29"] == "Easter Monday"
    assert y27["2027-05-03"] == "Early May bank holiday" and y27["2027-05-31"] == "Spring bank holiday"
    assert y27["2027-08-30"] == "Summer bank holiday"
    assert len(y27) == 10  # 8 holidays, plus two substitutes
    assert h(2022)["2022-06-02"] == "Spring bank holiday" and "2022-05-30" not in h(2022)
    assert h(2020)["2020-05-08"] == "Early May bank holiday" and "2020-05-04" not in h(2020)
    assert h(2032)["2032-12-27"] == "Christmas Day (substitute)"  # 25 Dec 2032 is a Saturday
    assert h(2033)["2033-12-27"] == "Christmas Day (substitute)"  # a Sunday: Boxing Day is the Monday
    assert holiday(dt.date(2027, 12, 25))[0] == "christmas"


def test_route_vanishing_after_christmas_is_seen_from_a_christmas_build():
    # Bug 9: the old baseline (first week minus 19 Dec - 3 Jan) was empty for a build on 20 Dec.
    f = _Feed()
    f.background()
    f.trips("SYRK", "8", f.service(MON_FRI, 20261101, 20261218), 25)
    christmas_weekdays = _dates("2026-12-21", "2026-12-31", skip={"2026-12-25", "2026-12-28"})
    f.trips("SYRK", "8", f.service(0, 0, 0, adds=christmas_weekdays), 24)
    f.trips("SYRK", "8", f.service(SAT, 20261219, 20270919), 18)  # Saturdays carry on
    f.trips("SYRK", "88", f.service(DAILY, 20261101, 20270919), 50)
    for start in ("2026-12-01", "2026-12-13", "2026-12-20"):
        res = look_ahead(f.db, dt.date.fromisoformat(start), 42)
        hits = [(d, p) for d, p in _all_findings(res) if "route 8 " in p]
        assert [d for d, _ in hits] == [dt.date(2027, 1, 4)], (start, hits)
        assert "no Mon" in hits[0][1] and "trips on route 8 from Mon 4 Jan 2027" in hits[0][1]
        assert any("route 8 " in p for p in res.rows[(dt.date(2027, 1, 4) - res.start).days]["problems"])


def test_previous_build_shows_a_route_that_stopped_before_the_build_date():
    prev = _Feed()
    prev.background(noc="SYRK", route="88")
    prev.trips("SYRK", "8", prev.service(MON_FRI, 20261101, 20261231), 25)
    prev.trips("SYRK", "8", prev.service(SAT, 20261101, 20270919), 18)
    cur = _Feed()
    cur.background(noc="SYRK", route="88")
    cur.trips("SYRK", "8", cur.service(SAT, 20261101, 20270919), 18)  # the weekday timetable is gone
    start = dt.date(2027, 1, 3)
    alone = look_ahead(cur.db, start, 42)
    assert not any("route 8 " in p for _, p in _all_findings(alone))
    assert any("--previous" in n for n in alone.notes)  # said, not silently skipped
    both = look_ahead(cur.db, start, 42, previous=prev.db)
    assert [d for d, p in _all_findings(both) if "route 8 " in p] == [dt.date(2027, 1, 4)]
    assert not any("--previous" in n for n in both.notes)


def test_school_routes_may_stop_for_holidays_but_not_for_good():
    f = _Feed()
    f.background()
    term = _dates("2026-11-30", "2026-12-18") + _dates("2027-01-04", "2027-02-12") + _dates("2027-02-22", "2027-03-26")
    f.trips("FSYO", "765", f.service(0, 0, 0, adds=term), 2)                               # next term published
    f.trips("FSYO", "766", f.service(0, 0, 0, adds=_dates("2026-11-30", "2026-12-18")), 2)  # not yet
    res = look_ahead(f.db, dt.date(2026, 12, 1), 42)
    found = _all_findings(res)
    assert not any("765" in p for r in res.rows for p in r["problems"])
    hits = [(d, p) for d, p in found if "766" in p]
    # Flagged from the likely start of term, not from the first day of the holidays.
    assert hits and hits[0][0] == dt.date(2027, 1, 4) and "school route 766" in hits[0][1]


def test_low_frequency_routes_are_checked_too():
    # Bug 12: routes with under 10 trips a day were never checked.
    f = _Feed()
    f.background()
    f.trips("FSYO", "216", f.service(MON_FRI | SAT, 20261101, 20270115), 1)
    f.trips("FSYO", "217", f.service(MON_FRI | SAT, 20261101, 20270930), 1)
    res = look_ahead(f.db, dt.date(2026, 12, 1), 60)
    hits = [(d, p) for d, p in _all_findings(res) if "route 216 " in p]
    assert hits == [(dt.date(2027, 1, 16), hits[0][1])] and "no trips at all on route 216" in hits[0][1]
    assert not any("217" in p for _, p in _all_findings(res))


def test_holidays_compared_with_sundays_and_with_each_other():
    # Bug 10: Christmas Day, Boxing Day and New Year's Day were allowlisted, so an operator losing its
    # New Year's Day service went unnoticed.
    f = _Feed()
    xmas_off = [20261225, 20261228, 20270101]
    for noc in ("FSYO", "SYRK"):
        f.trips(noc, "52", f.service(MON_FRI, 20261101, 20270930, removes=xmas_off), 60)
        f.trips(noc, "52", f.service(SAT, 20261101, 20270930, removes=[20261226]), 50)
        # Sunday timetable, also on the substitute bank holiday (Stagecoach's isn't, by mistake)
        f.trips(noc, "52", f.service(SUN, 20261101, 20270930, adds=[20261228] if noc == "FSYO" else []), 30)
    f.trips("FSYO", "52", f.service(0, 0, 0, adds=[20261226]), 20, first=7 * 3600)  # Boxing Day only
    res = look_ahead(f.db, dt.date(2026, 12, 1), 42)
    found = _all_findings(res)
    msg = lambda day: [p for d, p in found if d == day]  # noqa: E731
    assert msg(dt.date(2027, 1, 1)) == ["FSYO: only 0 trips on New Year's Day, but 20 on Boxing Day (Sat 26 Dec 2026)"]
    assert msg(dt.date(2026, 12, 25)) == []          # no service on Christmas Day is normal
    assert msg(dt.date(2026, 12, 26)) == []          # Stagecoach runs neither Boxing Day nor New Year's Day
    assert msg(dt.date(2026, 12, 28)) == ["SYRK: only 0 trips on Boxing Day (substitute) (a Sunday has about 30); "
                                          "the holiday timetable may not be published yet"]


def test_boxing_day_missing_from_the_data_is_reported_not_skipped():
    f = _Feed()
    f.background()
    res = look_ahead(f.db, dt.date(2026, 12, 28), 14)
    assert any("Boxing Day isn't in the data" in n for n in res.notes)


def test_bank_holiday_that_looks_like_an_ordinary_weekday():
    # Bug 11: BODS left the Summer bank holiday out of First's data, so it showed a normal Monday.
    f = _Feed(built_for="2027-07-26")
    for noc in ("FSYO", "SYRK"):
        hol = [20270830] if noc == "SYRK" else []      # only Stagecoach's data marks the holiday
        f.trips(noc, "52", f.service(MON_FRI, 20270101, 20271030, removes=hol), 60)
        f.trips(noc, "52", f.service(SUN, 20270101, 20271030, adds=hol), 30, first=8 * 3600)
    res = look_ahead(f.db, dt.date(2027, 7, 26), 42)
    hits = [p for d, p in _all_findings(res) if d == dt.date(2027, 8, 30)]
    assert len(hits) == 1 and hits[0].startswith("FSYO: Summer bank holiday has 60 trips, 100% the same "
                                                 "as an ordinary Monday")


def test_christmas_timetable_left_running():
    # Bug 11: a Fridays-only calendar from First's 27 Dec Christmas version, which BODS ran for 9 months.
    f = _Feed()
    f.background()
    f.trips("FSYO", "1", f.service(1 << 4, 20261227, 20270927, removes=[20270101]), 18)
    # Stagecoach's 19 Dec version is its real timetable from then on: it runs over Christmas too.
    f.trips("SYRK", "8", f.service(SAT, 20261219, 20270919), 18)
    f.trips("SYRK", "88", f.service(DAILY, 20261101, 20270919), 50)
    for start, first in (("2026-12-01", dt.date(2027, 1, 8)), ("2026-12-20", dt.date(2027, 1, 8)),
                         ("2027-03-01", dt.date(2027, 3, 5))):
        res = look_ahead(f.db, dt.date.fromisoformat(start), 42)
        found = _all_findings(res)
        hits = [(d, p) for d, p in found if "route 1 " in p]
        assert [d for d, _ in hits] == [first], (start, found)
        assert "Christmas timetable version (starting Sun 27 Dec 2026)" in hits[0][1]
        assert not any("route 8 " in p for _, p in found)


def test_extra_service_from_overlapping_timetables():
    f = _Feed()
    f.trips("FSYO", "52", f.service(DAILY, 20261101, 20270930), 100)
    # a second version from 4 Jan whose journeys are 5 minutes later: no exact duplicates
    f.trips("FSYO", "52", f.service(DAILY, 20270104, 20270930), 100, first=6 * 3600 + 300)
    res = look_ahead(f.db, dt.date(2026, 12, 1), 42)
    probs = {r["day"]: r["problems"] for r in res.rows}
    assert probs[dt.date(2027, 1, 4)] == ["FSYO: 200 trips, usually about 100: extra service"]
    assert probs[dt.date(2027, 1, 3)] == []


def test_far_future_problems_are_warnings_and_the_end_of_the_data_is_a_note():
    # Bug 12: only 42 days were checked. Later problems are now warnings; the end of the published data
    # (every route ending together) is a note, not a warning about every route.
    f = _Feed()
    f.background(end=20270827)
    f.trips("FSYO", "9", f.service(MON_FRI, 20261101, 20270430), 40)
    f.trips("FSYO", "10", f.service(DAILY, 20261101, 20270827), 40)
    res = look_ahead(f.db, dt.date(2026, 12, 1), 42)
    assert not res.problems
    assert [(w.day, w.kind) for w in res.warnings] == [(dt.date(2027, 5, 4), "route")]
    assert "no trips at all on route 9 from Tue 4 May 2027" in res.warnings[0].text
    assert any("thins out after Fri 27 Aug 2027" in n for n in res.notes)
    text = report(res, {"built_for": "2026-12-01"})
    assert "0 problem day(s) in the next 42 days, 1 warning(s) further ahead" in text
    assert "### Warnings" in text and "### Not checked" in text


def test_github_outputs(tmp_path, monkeypatch):
    path = tmp_path / "t.sqlite"
    f = _Feed(str(path))
    f.background()
    f.trips("FSYO", "9", f.service(MON_FRI, 20261101, 20270430), 40)
    f.db.commit()
    out, summary = tmp_path / "out", tmp_path / "summary"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert check_main([str(path), "--github", "--strict"]) == 0  # warnings alone don't fail
    assert out.read_text() == "problems=false\nwarnings=true\n"
    assert summary.read_text().startswith("## Timetable look-ahead: 0 problem day(s)")


def _cal(start: str, end: str) -> dict:
    return {"start_date": start, "end_date": end}


def test_open_ended_versions_end_when_the_next_one_starts():
    cal = {"term": _cal("20261127", "20270827"),      # BODS's 9-month end: no end date given
           "xmas": _cal("20261220", "20270920"),
           "jan": _cal("20270103", "20271003"),
           "fixed": _cal("20261127", "20261218")}     # operator's own end date: left alone
    exc = {"xmas_days": {20261221: 1, 20261222: 1}}   # Christmas weekdays as a date list
    caps = version_end_caps({"r": {"term", "xmas", "jan", "fixed", "xmas_days"}}, cal, exc)
    assert caps == {("r", "term"): 20261219, ("r", "xmas"): 20270102, ("r", "xmas_days"): 20270102}


def test_versions_only_compete_within_a_route():
    cal = {"a": _cal("20261127", "20270827"), "b": _cal("20270103", "20271003")}
    assert version_end_caps({"r1": {"a"}, "r2": {"b"}}, cal, {}) == {}


def test_newer_school_date_list_replaces_the_older_one():
    j = {("r", "old_mon_thu"): {(("s1", "s2"), 27000)}, ("r", "old_fri"): {(("s1", "s2"), 27000)},
         ("r", "new_mon_thu"): {(("s1", "s2"), 27000)}, ("r", "other"): {(("s9",), 30000)}}
    exc = {"old_mon_thu": {20261130: 1, 20270104: 1, 20270105: 1},
           "old_fri": {20261127: 1, 20270108: 1},
           "new_mon_thu": {20270104: 1, 20270105: 1},
           "other": {20270104: 1}}               # different journeys: not a replacement
    caps = date_list_caps({"r": set(exc)}, {}, exc, j)
    assert caps == {("r", "old_mon_thu"): 20270103}  # Fridays share no days with it, so they stay


# --- built database --------------------------------------------------------

@pytest.fixture(scope="module")
def db():
    con = sqlite3.connect(DB_PATH)
    yield con
    con.close()


@needs_db
def test_both_operators_present(db):
    nocs = {n for (n,) in db.execute("SELECT noc FROM agencies")}
    assert nocs == {"FSYO", "SYRK"}
    for noc in nocs:
        n = db.execute("""SELECT count(*) FROM trips t JOIN patterns p ON p.id = t.pattern_id
                          JOIN routes r ON r.id = p.route_id JOIN agencies a ON a.id = r.agency_id
                          WHERE a.noc = ?""", (noc,)).fetchone()[0]
        assert n > 1000, noc


@needs_db
def test_reasonable_sizes(db):
    assert db.execute("SELECT count(*) FROM stops WHERE in_area = 1").fetchone()[0] > 2000
    assert db.execute("SELECT count(*) FROM routes").fetchone()[0] > 50


@needs_db
def test_city_centre_stop_has_departures_from_both_operators(db):
    stop = db.execute("SELECT id FROM stops WHERE atco = '370022871'").fetchone()  # Church St/High St HS4
    assert stop, "Church Street/High Street HS4 missing"
    built_for = dt.date.fromisoformat(db.execute("SELECT value FROM meta WHERE key='built_for'").fetchone()[0])
    # next weekday on or after the build date, 08:00-20:00
    day = built_for + dt.timedelta(days=(7 - built_for.weekday()) % 7 if built_for.weekday() > 4 else 0)
    rows = db.execute(DEPARTURES_SQL, dict(stop=stop[0], date=int(day.strftime("%Y%m%d")),
                                           dow=day.weekday(), start=8 * 3600, end=20 * 3600)).fetchall()
    assert len(rows) > 50
    assert {noc for _, noc, _, _ in rows} == {"FSYO", "SYRK"}


@needs_db
def test_stop_distances_are_ordered_and_on_the_shape(db):
    shapes = {i: [(a / 1e5, b / 1e5) for a, b in struct.iter_unpack("<ii", blob)]
              for i, blob in db.execute("SELECT id, points FROM shapes")}
    stops = {i: (la, lo) for i, la, lo in db.execute("SELECT id, lat, lon FROM stops")}
    offsets, unordered = [], 0
    for pid, shape_id in db.execute("SELECT id, shape_id FROM patterns WHERE shape_id IS NOT NULL"):
        rows = db.execute("SELECT stop_id, dist FROM pattern_stops WHERE pattern_id = ? ORDER BY idx",
                          (pid,)).fetchall()
        dists = [d for _, d in rows]
        unordered += any(b < a for a, b in zip(dists, dists[1:]))
        pts = shapes[shape_id]
        k, c = 111_320, math.cos(math.radians(pts[0][0]))
        xy = [(lo * k * c, la * k) for la, lo in pts]
        cum = [0.0]
        for (x1, y1), (x2, y2) in zip(xy, xy[1:]):
            cum.append(cum[-1] + math.hypot(x2 - x1, y2 - y1))
        seg = 0
        for stop_id, d in rows:
            while seg < len(cum) - 2 and cum[seg + 1] < d:
                seg += 1
            span = cum[seg + 1] - cum[seg]
            t = (d - cum[seg]) / span if span else 0.0
            x = xy[seg][0] + t * (xy[seg + 1][0] - xy[seg][0])
            y = xy[seg][1] + t * (xy[seg + 1][1] - xy[seg][1])
            la, lo = stops[stop_id]
            offsets.append(math.hypot(lo * k * c - x, la * k - y))
    offsets.sort()
    n = len(offsets)
    print(f"\nstop->shape offset m: median {offsets[n // 2]:.1f} p95 {offsets[int(n * .95)]:.1f} "
          f"p99 {offsets[int(n * .99)]:.1f} max {offsets[-1]:.0f}; >100 m: {sum(o > 100 for o in offsets)}/{n}")
    assert unordered == 0
    assert offsets[int(n * 0.99)] < 60
