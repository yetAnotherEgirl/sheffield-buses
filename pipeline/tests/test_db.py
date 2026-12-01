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
from collections import Counter
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_db import (SCHEMA, bank_holidays, carry_day_status, check_nye_copies, date_list_caps,  # noqa: E402
                      easter, fix_bods_calendar, nye_needs_carrying, previous_day_status, project_stops,
                      restore_holiday_collisions, shift, simplify, version_end_caps)
from check_db import look_ahead  # noqa: E402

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


DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def _cal(start: str, end: str, days: str = "1111111") -> dict:
    """A calendar.txt row; `days` is Monday..Sunday as 0/1."""
    return {"start_date": start, "end_date": end, **{d: b for d, b in zip(DAYS, days)}}


def _bugged_feed(n_regular: int = 60):
    """A small feed shaped like BODS Yorkshire 2026-11-27: regular services carry the
    bank holidays plus a bogus removal on 1 Dec (their 'not on New Year's Eve')."""
    cal, exc = {}, {}
    holidays = [20261224, 20261225, 20261226, 20261228, 20270101]
    for i in range(n_regular):
        cal[f"reg{i}"] = _cal("20261127", "20270827")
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
    cal["tues_off"] = _cal("20261127", "20270827")
    exc["tues_off"] = {20261201: 2, 20261208: 2, 20261215: 2}
    # school-holiday-only service: removed on every school day
    cal["hols"] = _cal("20261127", "20270827")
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
        cal[f"ok{i}"] = _cal("20261127", "20270827")
        exc[f"ok{i}"] = {20261224: 2, 20261231: 2}  # New Year's Eve converted correctly
    before = {k: dict(v) for k, v in exc.items()}
    changes, _ = fix_bods_calendar(cal, exc)
    assert changes == [] and exc == before


def test_1_dec_left_alone_when_new_years_eve_converts_correctly():
    # A spike of one-off exceptions on 1 Dec, but 31 Dec repeats Christmas Eve: BODS has
    # fixed its New Year's Eve conversion, so 1 Dec is something else and must be kept.
    cal, exc = {}, {}
    for i in range(60):
        cal[f"s{i}"] = _cal("20261127", "20270827")
        exc[f"s{i}"] = {20261201: 2, 20261224: 2, 20261231: 2}
    changes, notes = fix_bods_calendar(cal, exc)
    assert changes == [] and all(e[20261201] == 2 for e in exc.values())
    assert any("New Year's Eve present" in n for n in notes)


# --- holiday dates -----------------------------------------------------------

def _d(s: str) -> dt.date:
    return dt.date.fromisoformat(s)


def test_easter_dates():
    known = {2022: "2022-04-17", 2024: "2024-03-31", 2025: "2025-04-20", 2026: "2026-04-05",
             2027: "2027-03-28", 2028: "2028-04-16", 2029: "2029-04-01", 2038: "2038-04-25"}
    assert {y: easter(y) for y in known} == {y: _d(s) for y, s in known.items()}


@pytest.mark.parametrize("year, expected", [
    # gov.uk England and Wales dates; *Holiday codes are None when the holiday isn't moved
    (2026, dict(NewYearsDay="2026-01-01", NewYearsDayHoliday=None, GoodFriday="2026-04-03",
                EasterMonday="2026-04-06", MayDay="2026-05-04", SpringBank="2026-05-25",
                LateSummerBankHolidayNotScotland="2026-08-31", ChristmasDay="2026-12-25",
                ChristmasDayHoliday=None, BoxingDay="2026-12-26", BoxingDayHoliday="2026-12-28")),
    (2027, dict(NewYearsDay="2027-01-01", NewYearsDayHoliday=None, GoodFriday="2027-03-26",
                EasterMonday="2027-03-29", MayDay="2027-05-03", SpringBank="2027-05-31",
                LateSummerBankHolidayNotScotland="2027-08-30", ChristmasDayHoliday="2027-12-27",
                BoxingDayHoliday="2027-12-28")),
    (2022, dict(NewYearsDayHoliday="2022-01-03", BoxingDay="2022-12-26", BoxingDayHoliday=None,
                ChristmasDayHoliday="2022-12-27")),
    (2023, dict(NewYearsDayHoliday="2023-01-02", MayDay="2023-05-01", SpringBank="2023-05-29")),
    (2028, dict(NewYearsDayHoliday="2028-01-03", ChristmasDayHoliday=None, BoxingDayHoliday=None,
                LateSummerBankHolidayNotScotland="2028-08-28")),
])
def test_bank_holidays(year, expected):
    got = bank_holidays(year)
    assert {k: got[k] for k in expected} == {k: v and _d(v) for k, v in expected.items()}


# --- displacement codes written on the holiday itself ------------------------

def test_new_years_day_timetable_restored_when_1_jan_is_a_weekday():
    # First's 27 Dec 2026 Christmas version: Friday journeys exist only for Fri 1 Jan, marked
    # "runs on New Year's Day, not on the New Year's Day holiday"; BODS removed them on 1 Jan.
    cal = {"nyd": _cal("20261227", "20270927", "0000100"),
           "school": _cal("20261220", "20270102", "1111100")}
    exc = {"nyd": {20261228: 2, 20270101: 2, 20270326: 2, 20270329: 2},
           # removed on every weekday of its version (school buses over Christmas): genuine
           "school": {d: 2 for d in _weekdays("2026-12-20", "2027-01-02")}}
    keys = [("nyd", 20270102), ("school", 0)]
    assert restore_holiday_collisions(keys, cal, exc) == {("nyd", 20270102): 20270101}
    # Left uncut on a route where BODS filed the line's other versions under another route id:
    # the open-ended calendar ends where the same service is cut elsewhere.
    keys = [("nyd", 20270102), ("nyd", 0)]
    assert restore_holiday_collisions(keys, cal, exc) == {("nyd", 20270102): 20270101, ("nyd", 0): 20270101}
    # Uncut and never cut anywhere: a Friday service for months, so 1 Jan is a genuine removal.
    assert restore_holiday_collisions([("nyd", 0)], cal, exc) == {}


def test_operator_end_date_is_not_stretched_to_another_routes_cut_off():
    cal = {"fri": _cal("20261227", "20270331", "0000100")}  # the operator's own end date
    exc = {"fri": {20270101: 2}}
    assert restore_holiday_collisions([("fri", 20270102), ("fri", 0)], cal, exc) == {("fri", 20270102): 20270101}


def test_regular_service_removed_on_new_years_day_is_left_alone():
    cal = {"fri": _cal("20261127", "20270827", "0000100"),
           "short": _cal("20261231", "20270108", "0000100"),   # two Fridays: 1 Jan isn't its only day
           "extra": _cal("20261227", "20270102", "0000100")}   # runs on another listed day too
    exc = {"fri": {20270101: 2}, "short": {20270101: 2}, "extra": {20270101: 2, 20261229: 1}}
    assert restore_holiday_collisions([("fri", 0), ("short", 0), ("extra", 0)], cal, exc) == {}


def test_no_collision_when_the_holiday_is_moved():
    # 1 Jan 2028 is a Saturday: the New Year's Day holiday is Mon 3 Jan, so a removal on
    # either day is what the operator said, not a collision.
    cal = {"sat": _cal("20271226", "20280926", "0000010"), "mon": _cal("20280102", "20281002", "1000000")}
    exc = {"sat": {20280101: 2}, "mon": {20280103: 2}}
    keys = [("sat", 20280101), ("mon", 20280108)]
    assert restore_holiday_collisions(keys, cal, exc) == {}


def test_boxing_day_collision_in_a_year_it_falls_on_a_weekday():
    # Tue 26 Dec 2028: no Boxing Day holiday, so BODS would write it on 26 Dec itself.
    cal = {"bd": _cal("20281224", "20290924", "0100000")}
    exc = {"bd": {20281226: 2}}
    assert restore_holiday_collisions([("bd", 20281230)], cal, exc) == {("bd", 20281230): 20281226}


# --- bank holidays missing from the feed --------------------------------------

def _truncated_feed(year: int, drop_late_summer: bool = True):
    """Services from 27 Nov of `year`-1, with exceptions only up to 9 months after the
    feed start (as BODS writes them) but calendars that run further."""
    h = bank_holidays(year)
    monday_hols = [int(h[k].strftime("%Y%m%d")) for k in ("EasterMonday", "MayDay", "SpringBank")]
    late = int(h["LateSummerBankHolidayNotScotland"].strftime("%Y%m%d"))
    good_friday = int(h["GoodFriday"].strftime("%Y%m%d"))
    start, horizon, end = f"{year - 1}1127", int(f"{year}0827"), f"{year}1004"
    cal, exc = {}, {}
    for i in range(40):  # regular Monday-Friday: off on every holiday
        cal[f"reg{i}"] = _cal(start, end, "1111100")
        exc[f"reg{i}"] = {d: 2 for d in [*monday_hols, good_friday]}
        exc[f"reg{i}"][horizon] = 2  # something on the last day BODS covers
    cal["sunday"] = _cal(start, end, "0000001")       # Sunday service on holiday Mondays
    exc["sunday"] = {d: 1 for d in monday_hols}
    exc["hol_list"] = {d: 1 for d in [good_friday, *monday_hols]}  # date list of holidays
    cal["mixed"] = _cal(start, end, "1111100")
    exc["mixed"] = {monday_hols[0]: 2}                # off on one Monday holiday only
    cal["summer"] = _cal(f"{year}0601", end, "1111100")   # starts after the other holidays
    cal["ended"] = _cal(start, f"{year}0827", "1111100")
    exc["ended"] = {d: 2 for d in monday_hols}
    cal["gf_on"] = _cal(start, end, "1111100")       # runs Good Friday, not the Mondays
    exc["gf_on"] = {d: 2 for d in monday_hols}
    if not drop_late_summer:
        for sid in [*(f"reg{i}" for i in range(40)), "ended", "gf_on"]:
            if int(cal[sid]["end_date"]) >= late:
                exc[sid][late] = 2
        exc["sunday"][late] = exc["hol_list"][late] = 1
    return cal, exc, late


@pytest.mark.parametrize("year", [2027, 2028, 2033])  # Late Summer after 27 Aug
def test_late_summer_holiday_inferred_past_the_exception_horizon(year):
    cal, exc, late = _truncated_feed(year)
    changes, notes = fix_bods_calendar(cal, exc)
    assert exc["reg0"][late] == 2 and exc["gf_on"][late] == 2
    assert exc["sunday"][late] == 1 and exc["hol_list"][late] == 1
    assert late not in exc["mixed"] and late not in exc.get("summer", {}) and late not in exc["ended"]
    assert {c[4] for c in changes} == {"holiday-inferred"}
    assert any("after the feed's last exception date" in n for n in notes)


def test_late_summer_left_alone_when_the_feed_has_it():
    cal, exc, late = _truncated_feed(2027, drop_late_summer=False)
    before = {k: dict(v) for k, v in exc.items()}
    changes, _ = fix_bods_calendar(cal, exc)
    assert changes == [] and exc == before


def test_holiday_with_far_too_few_exceptions_is_inferred():
    # Spring bank holiday dropped (a code BODS failed to convert), inside the horizon.
    cal, exc, late = _truncated_feed(2027, drop_late_summer=False)
    for e in exc.values():
        e.pop(20270531, None)
    fix_bods_calendar(cal, exc)
    assert exc["reg0"][20270531] == 2 and exc["sunday"][20270531] == 1
    assert exc["mixed"].get(20270531) is None


# --- New Year's Eve copied across a timetable change --------------------------

def _nye_route(same_journeys: bool):
    """First's pattern: a 20 Dec Christmas version, replaced by a 27 Dec one; New Year's Eve
    journeys (a date list) copied from Christmas Eve in the older version."""
    cal = {"v20": _cal("20261220", "20270920"), "v27": _cal("20261227", "20270927", "1110111")}  # no Thursday
    exc = {"v20": {20261224: 2, 20261225: 2, 20261226: 2, 20261231: 2},
           "v27": {20261228: 2, 20270101: 2},
           "nye": {20261224: 1, 20261231: 1}}
    caps = {("r", "v20"): 20261226, ("r", "nye"): 20261226, ("r", "v27"): 20270102}
    j = {("r", "v20"): {(("a", "b"), 25200)}, ("r", "nye"): {(("a", "b"), 30000)},
         ("r", "v27"): {(("a", "b"), 25200 if same_journeys else 26100)}}
    return {"r": {"v20", "v27", "nye"}}, cal, exc, caps, j


def test_new_years_eve_copy_confirmed_when_versions_match():
    rs, cal, exc, caps, j = _nye_route(True)
    notes, warnings = check_nye_copies(rs, cal, exc, caps, j, {("nye", 20261231)}, {"r": "52"})
    assert warnings == [] and "on 1 routes" in notes[0]


def test_new_years_eve_copy_flagged_when_versions_differ():
    rs, cal, exc, caps, j = _nye_route(False)
    _, warnings = check_nye_copies(rs, cal, exc, caps, j, {("nye", 20261231)}, {"r": "52"})
    assert len(warnings) == 1 and warnings[0].startswith("route 52: New Year's Eve 20261231 copied")
    assert "Sun, Tue, Wed" in warnings[0]  # 20/27, 22/29, 23/30 Dec; the rest are holidays


def test_new_version_without_new_years_eve_information_is_flagged():
    rs, cal, exc, caps, j = _nye_route(True)
    cal["thu"] = _cal("20261228", "20270928", "0001000")   # starts after Christmas Eve
    rs["r"].add("thu")
    j[("r", "thu")] = {(("a", "b"), 40000)}
    _, warnings = check_nye_copies(rs, cal, exc, caps, j, {("nye", 20261231)}, {"r": "52"})
    assert warnings == ["route 52: service thu starts 20261228 and runs on 20261231 with no New Year's Eve information"]



# --- New Year's Eve carried forward from the previous build -------------------

def test_carrying_needed_only_once_christmas_eve_has_left_the_feed():
    full = {f"s{i}": {20261224: 2} for i in range(60)}
    assert not nye_needs_carrying(full, 2026, 20261127, 20261130)            # copy from Christmas Eve
    assert nye_needs_carrying({}, 2026, 20261227, 20261226)                  # feed published 27 Dec
    assert nye_needs_carrying({}, 2026, 20261127, 20261227)                  # old feed, built 28 Dec
    assert not nye_needs_carrying({}, 2027, 20270210, 20270209)              # Christmas still far off
    assert not nye_needs_carrying({}, 2027, 20270102, 20270101)              # 31 Dec is behind us
    assert nye_needs_carrying({}, 2026, 20270101, 20261231)                  # built 1 Jan: yesterday's trips


def _previous_db(path, built_for="2026-12-01"):
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    db.executescript(f"""
        INSERT INTO meta VALUES ('built_for', '{built_for}'), ('version', '202612011616');
        INSERT INTO agencies VALUES (1, 'FSYO', 'First'), (2, 'TLCT', 'Other');
        INSERT INTO routes VALUES (1, 1, '52', ''), (2, 2, '99', '');
        INSERT INTO stops VALUES (1, 'A', NULL, 'a', NULL, NULL, NULL, 0, 0, 1),
                                 (2, 'B', NULL, 'b', NULL, NULL, NULL, 0, 0, 1);
        INSERT INTO patterns VALUES (1, 1, 0, NULL), (2, 2, 0, NULL);
        INSERT INTO pattern_stops VALUES (1, 0, 1, 0, 0, 0), (1, 1, 2, 0, 0, 0), (2, 0, 1, 0, 0, 0), (2, 1, 2, 0, 0, 0);
        -- 1: Mon-Fri, off on 31 Dec; 2: New Year's Eve date list; 3: Thursdays, running
        INSERT INTO services VALUES (1, 31, 20261127, 20270827), (2, 0, 0, 0), (3, 8, 20261127, 20270827);
        INSERT INTO service_exceptions VALUES (1, 20261231, 2), (2, 20261224, 1), (2, 20261231, 1);
        INSERT INTO trips VALUES (1, 1, 1, 1, '', 25200, NULL, NULL), (2, 1, 1, 2, '', 30000, NULL, NULL),
                                 (3, 1, 1, 3, '', 30000, NULL, NULL), (4, 2, 1, 3, '', 25200, NULL, NULL);
    """)
    db.commit()
    db.close()


def test_previous_day_status(tmp_path):
    _previous_db(tmp_path / "prev.sqlite")
    running, total, version = previous_day_status(str(tmp_path / "prev.sqlite"), ("FSYO", "SYRK"), 20261231)
    k1, k2 = ("FSYO", "52", ("A", "B"), 25200), ("FSYO", "52", ("A", "B"), 30000)
    assert total == {k1: 1, k2: 2} and running == {k2: 2} and version == "202612011616"  # TLCT ignored


def test_previous_db_that_cannot_be_used(tmp_path):
    _previous_db(tmp_path / "late.sqlite", built_for="2027-01-02")
    with pytest.raises(ValueError, match="built for"):
        previous_day_status(str(tmp_path / "late.sqlite"), ("FSYO",), 20261231)
    with pytest.raises(ValueError):
        previous_day_status(str(tmp_path / "missing.sqlite"), ("FSYO",), 20261231)


def test_carry_day_status_keeps_the_number_of_running_copies():
    k1, k2, k3 = ("FSYO", "52", ("A", "B"), 25200), ("FSYO", "52", ("A", "B"), 30000), ("FSYO", "7", ("C",), 1)
    running, total = Counter({k2: 1}), Counter({k1: 1, k2: 1})
    # k2 is in three timetable versions in the new feed; the one in force on the day runs
    new = {"t1": k1, "old": k2, "in_force": k2, "later": k2, "unknown": k3}
    rank = {"t1": 0, "old": 2, "in_force": 0, "later": 1, "unknown": 0}.get
    assert carry_day_status(new, running, total, rank) == {"t1": 2, "in_force": 1, "old": 2, "later": 2}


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
    rows = {r["day"]: r for r in look_ahead(db, dt.date(2026, 12, 1), 21)}
    assert rows[dt.date(2026, 12, 8)]["problems"][0].startswith("FSYO: only 0 trips")
    assert any("duplicated" in p for p in rows[dt.date(2026, 12, 15)]["problems"])
    assert rows[dt.date(2026, 12, 2)]["problems"] == []
    assert rows[dt.date(2026, 12, 10)]["problems"] == ["FSYO: no trips on route 7"]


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
