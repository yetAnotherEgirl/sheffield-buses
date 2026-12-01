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
import zipfile
from collections import Counter
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_db import (ALL_DAYS, DAY_COLS, DEFAULT_BBOX, FOREVER, SCHEMA, bank_holidays, build,  # noqa: E402
                      carry_day_status, missing_journeys,
                      check_nye_copies, cut_offs, date_list_caps, easter, fix_bods_calendar,
                      nye_needs_carrying, open_ended, previous_day_status, project_stops,
                      restore_holiday_collisions, service_rows, shape_version_starts, shift, simplify,
                      version_end_caps)
from check_db import bank_holidays as check_bank_holidays  # noqa: E402
from check_db import easter as check_easter, holiday, look_ahead, report  # noqa: E402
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


DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def _upto(day: int) -> tuple:
    """Blocked periods of a service cut off after `day` (0: not cut off)."""
    return ((shift(day, 1), FOREVER, ALL_DAYS),) if day else ()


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
    keys = [("nyd", _upto(20270102)), ("school", _upto(0))]
    assert restore_holiday_collisions(keys, cal, exc) == {("nyd", _upto(20270102)): 20270101}
    # Left uncut on a route where BODS filed the line's other versions under another route id:
    # the open-ended calendar ends where the same service is cut elsewhere.
    keys = [("nyd", _upto(20270102)), ("nyd", _upto(0))]
    assert restore_holiday_collisions(keys, cal, exc) == {("nyd", _upto(20270102)): 20270101,
                                                          ("nyd", _upto(0)): 20270101}
    # Uncut and never cut anywhere: a Friday service for months, so 1 Jan is a genuine removal.
    assert restore_holiday_collisions([("nyd", _upto(0))], cal, exc) == {}


def test_operator_end_date_is_not_stretched_to_another_routes_cut_off():
    cal = {"fri": _cal("20261227", "20270331", "0000100")}  # the operator's own end date
    exc = {"fri": {20270101: 2}}
    keys = [("fri", _upto(20270102)), ("fri", _upto(0))]
    assert restore_holiday_collisions(keys, cal, exc) == {("fri", _upto(20270102)): 20270101}


def test_regular_service_removed_on_new_years_day_is_left_alone():
    cal = {"fri": _cal("20261127", "20270827", "0000100"),
           "short": _cal("20261231", "20270108", "0000100"),   # two Fridays: 1 Jan isn't its only day
           "extra": _cal("20261227", "20270102", "0000100")}   # runs on another listed day too
    exc = {"fri": {20270101: 2}, "short": {20270101: 2}, "extra": {20270101: 2, 20261229: 1}}
    assert restore_holiday_collisions([("fri", _upto(0)), ("short", _upto(0)), ("extra", _upto(0))], cal, exc) == {}


def test_no_collision_when_the_holiday_is_moved():
    # 1 Jan 2028 is a Saturday: the New Year's Day holiday is Mon 3 Jan, so a removal on
    # either day is what the operator said, not a collision.
    cal = {"sat": _cal("20271226", "20280926", "0000010"), "mon": _cal("20280102", "20281002", "1000000")}
    exc = {"sat": {20280101: 2}, "mon": {20280103: 2}}
    keys = [("sat", _upto(20280101)), ("mon", _upto(20280108))]
    assert restore_holiday_collisions(keys, cal, exc) == {}


def test_boxing_day_collision_in_a_year_it_falls_on_a_weekday():
    # Tue 26 Dec 2028: no Boxing Day holiday, so BODS would write it on 26 Dec itself.
    cal = {"bd": _cal("20281224", "20290924", "0100000")}
    exc = {"bd": {20281226: 2}}
    assert restore_holiday_collisions([("bd", _upto(20281230))], cal, exc) == {("bd", _upto(20281230)): 20281226}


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
    caps = {("r", "v20"): _upto(20261226), ("r", "nye"): _upto(20261226), ("r", "v27"): _upto(20270102)}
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
    running, total, version, journeys = previous_day_status(str(tmp_path / "prev.sqlite"), ("FSYO", "SYRK"), 20261231)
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


def test_previous_day_status_returns_the_running_journeys_in_full(tmp_path):
    _previous_db(tmp_path / "prev.sqlite")
    _, _, _, journeys = previous_day_status(str(tmp_path / "prev.sqlite"), ("FSYO",), 20261231)
    j = journeys[("FSYO", "52", ("A", "B"), 30000)]
    assert len(j) == 2 and j[0]["stops"] == [("A", 0, 0), ("B", 0, 0)] and j[0]["short"] == "52"
    assert ("FSYO", "52", ("A", "B"), 25200) not in journeys  # removed that day


def test_missing_journeys_are_the_running_copies_not_found():
    k1, k2 = ("FSYO", "52", ("A", "B"), 25200), ("FSYO", "52", ("A", "B"), 30000)
    journeys = {k1: [{"id": 1}], k2: [{"id": 2}, {"id": 3}]}
    running = Counter({k1: 1, k2: 2})
    assert missing_journeys(running, Counter({k1: 1, k2: 1}), journeys) == [{"id": 2}]
    assert missing_journeys(running, Counter({k1: 2, k2: 2}), journeys) == []


def _mini_gtfs(path, christmas_eve_version: bool):
    """A one-route feed with a 27 Dec timetable that has no Thursday journeys. Before Christmas
    it also has a Christmas Eve/New Year's Eve-only journey; published after Christmas, BODS
    has dropped it with the version it belonged to."""
    files = {
        "agency.txt": "agency_id,agency_name,agency_url,agency_timezone,agency_noc\nOP1,First,x,Europe/London,FSYO\n",
        "routes.txt": "route_id,agency_id,route_short_name,route_long_name,route_type\nR1,OP1,52,Long,3\n",
        "stops.txt": "stop_id,stop_name,stop_lat,stop_lon\nA,a,53.38,-1.47\nB,b,53.39,-1.46\nC,c,53.40,-1.45\n",
        "calendar.txt": "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
                        "V27,1,1,1,0,0,1,1,20261227,20270927\n",
        "calendar_dates.txt": "service_id,date,exception_type\nV27,20261228,2\n",
        "trips.txt": "route_id,service_id,trip_id,vehicle_journey_code\nR1,V27,t27,VJ1\n",
        "stop_times.txt": "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"
                          "t27,07:00:00,07:00:00,A,1\nt27,07:10:00,07:10:00,B,2\n",
        "shapes.txt": "shape_id,shape_pt_lat,shape_pt_lon,shape_pt_sequence\n",
    }
    if christmas_eve_version:
        files["calendar_dates.txt"] += "NYE,20261224,1\nNYE,20261231,1\n"
        files["trips.txt"] += "R1,NYE,tnye,VJ9\n"
        files["stop_times.txt"] += "tnye,09:00:00,09:00:00,A,1\ntnye,09:20:00,09:20:00,C,2\n"
    with zipfile.ZipFile(path, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)


def _day_trips(path, day):
    running = previous_day_status(str(path), ("FSYO",), day, previous=False)[0]
    return sorted((k[2], k[3]) for k, n in running.items() for _ in range(n))


def test_new_years_eve_journeys_copied_from_the_previous_build(tmp_path):
    _mini_gtfs(tmp_path / "dec01.zip", True)
    build(str(tmp_path / "dec01.zip"), None, str(tmp_path / "dec01.sqlite"), ("FSYO",), DEFAULT_BBOX,
          dt.date(2026, 12, 1))
    assert _day_trips(tmp_path / "dec01.sqlite", 20261231) == [(("A", "C"), 32400)]
    _mini_gtfs(tmp_path / "dec28.zip", False)
    meta = build(str(tmp_path / "dec28.zip"), None, str(tmp_path / "dec28.sqlite"), ("FSYO",), DEFAULT_BBOX,
                 dt.date(2026, 12, 28), previous_db=str(tmp_path / "dec01.sqlite"))
    assert _day_trips(tmp_path / "dec28.sqlite", 20261231) == [(("A", "C"), 32400)]
    assert _day_trips(tmp_path / "dec28.sqlite", 20270102) == [(("A", "B"), 25200)]  # only on 31 Dec
    assert meta["nye_carried_forward"].startswith("20261231: 1 trips from") and "1 copied" in meta["nye_carried_forward"]
    con = sqlite3.connect(tmp_path / "dec28.sqlite")
    assert dict(con.execute("SELECT key, value FROM meta"))["nye_carried_forward"] == meta["nye_carried_forward"]


def test_partial_carry_is_not_reported(tmp_path):
    # The previous build ran a New Year's Eve trip for an operator this build doesn't have.
    _mini_gtfs(tmp_path / "dec01.zip", True)
    build(str(tmp_path / "dec01.zip"), None, str(tmp_path / "dec01.sqlite"), ("FSYO",), DEFAULT_BBOX,
          dt.date(2026, 12, 1))
    con = sqlite3.connect(tmp_path / "dec01.sqlite")
    con.execute("INSERT INTO agencies VALUES (99, 'SYRK', 'Stagecoach')")
    con.execute("INSERT INTO routes VALUES (99, 99, '88', '')")
    con.execute("INSERT INTO patterns SELECT 99, 99, direction, shape_id FROM patterns LIMIT 1")
    con.execute("INSERT INTO pattern_stops SELECT 99, idx, stop_id, dist, pickup, dropoff FROM pattern_stops "
                "WHERE pattern_id = (SELECT min(pattern_id) FROM pattern_stops)")
    con.execute("INSERT INTO trips SELECT 99, 99, timing_id, service_id, headsign, start_time, block, vj_code "
                "FROM trips WHERE start_time = 32400")
    con.commit()
    con.close()
    _mini_gtfs(tmp_path / "dec28.zip", False)
    meta = build(str(tmp_path / "dec28.zip"), None, str(tmp_path / "dec28.sqlite"), ("FSYO", "SYRK"),
                 DEFAULT_BBOX, dt.date(2026, 12, 28), previous_db=str(tmp_path / "dec01.sqlite"))
    assert "nye_carried_forward" not in meta
    con = sqlite3.connect(tmp_path / "dec28.sqlite")
    assert "nye_carried_forward" not in dict(con.execute("SELECT key, value FROM meta"))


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
        hols = [int(d.strftime("%Y%m%d")) for y in (2026, 2027) for d in check_bank_holidays(y)]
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
    h = lambda y: {d.isoformat(): name for d, (_, name) in check_bank_holidays(y).items()}  # noqa: E731
    assert check_easter(2024) == dt.date(2024, 3, 31) and check_easter(2025) == dt.date(2025, 4, 20)
    assert check_easter(2027) == dt.date(2027, 3, 28) and check_easter(2038) == dt.date(2038, 4, 25)
    assert all(check_easter(y) == easter(y) for y in range(1990, 2100))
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


def _runs(cal: dict, exc: dict, blocks: dict, route: str, sid: str, day: int, since: int = 20261130) -> bool:
    """Whether the app would run `sid` on `route` on `day`, after build() applied the blocked periods."""
    c = cal.get(sid)
    start, end, rows = service_rows(c, exc.get(sid, {}), blocks.get((route, sid), ()), since, set())
    t = rows.get(day)
    if t is not None:
        return t == 1
    return bool(c) and c[DAY_COLS[dt.date(day // 10000, day // 100 % 100, day % 100).weekday()]] == "1" \
        and start <= day <= end


CUT = lambda day: ((day, FOREVER, ALL_DAYS),)  # noqa: E731  (blocked from `day` for good)


def test_open_ended_versions_end_when_the_next_one_starts():
    cal = {"term": _cal("20261127", "20270827"),      # BODS's 9-month end: no end date given
           "xmas": _cal("20261220", "20270920"),
           "jan": _cal("20270103", "20271003"),
           "fixed": _cal("20261127", "20261218")}     # operator's own end date: left alone
    exc = {"xmas_days": {20261221: 1, 20261222: 1}}   # Christmas weekdays as a date list
    caps = version_end_caps({"r": {"term", "xmas", "jan", "fixed", "xmas_days"}}, cal, exc)
    assert caps == {("r", "term"): CUT(20261220), ("r", "xmas"): CUT(20270103), ("r", "xmas_days"): CUT(20270103)}
    assert _runs(cal, exc, caps, "r", "term", 20261218) and not _runs(cal, exc, caps, "r", "term", 20261221)


def test_versions_only_compete_within_a_route():
    cal = {"a": _cal("20261127", "20270827"), "b": _cal("20270103", "20271003")}
    assert version_end_caps({"r1": {"a"}, "r2": {"b"}}, cal, {}) == {}


def _first_like_operator(n_peers: int = 10):
    """Peers have term (22 Nov), Christmas (20 and 27 Dec) and new term (3 Jan) versions."""
    cal = {"term": _cal("20261127", "20270827"), "xmas_sat": _cal("20261220", "20270920", "0000010"),
           "nyd_fri": _cal("20261227", "20270927", "0000100"), "jan": _cal("20270103", "20271003")}
    rs = {f"peer{i}": {"term", "xmas_sat", "nyd_fri", "jan"} for i in range(n_peers)}
    return cal, rs


def test_line_dropped_from_its_services_next_version_ends_with_the_others():
    # Bug 5: 20A ran only in the Christmas versions of service 20; 1 only on New Year's Day.
    # Neither has a 3 Jan version of its own, so nothing on their routes ended the 27 Dec version.
    cal, rs = _first_like_operator()
    rs["20A"] = {"xmas_sat", "nyd_fri"}
    rs["1"] = {"nyd_fri"}
    ops = {r: "FSYO" for r in rs}
    notes = []
    caps = version_end_caps(rs, cal, {}, route_operator=ops, notes=notes)
    assert caps[("peer0", "nyd_fri")] == CUT(20270103)
    assert caps[("20A", "xmas_sat")] == CUT(20261227)
    assert caps[("20A", "nyd_fri")] == CUT(20270103)
    assert caps[("1", "nyd_fri")] == CUT(20270103)
    assert not _runs(cal, {}, caps, "1", "nyd_fri", 20270108)  # not every Friday until September
    assert len(notes) == 2
    # Without knowing the operator, nothing is inferred (and the 27 Dec version runs on).
    assert ("1", "nyd_fri") not in version_end_caps(rs, cal, {})


def test_operator_versions_do_not_end_lines_unchanged_since_the_base_timetable():
    cal, rs = _first_like_operator()
    rs["unchanged"] = {"term"}  # in no later version: TXC keeps it running
    caps = version_end_caps(rs, cal, {}, route_operator={r: "FSYO" for r in rs})
    assert ("unchanged", "term") not in caps


def test_operator_versions_only_end_short_lived_versions():
    cal = {"spring": _cal("20270103", "20271003"), "summer": _cal("20270601", "20280301")}
    rs = {f"peer{i}": {"term", "spring", "summer"} for i in range(5)}
    cal["term"] = _cal("20261127", "20270827")
    rs["new_route"] = {"spring"}  # a line from 3 Jan missing from the June version: months later, kept
    caps = version_end_caps(rs, cal, {}, route_operator={r: "FSYO" for r in rs})
    assert caps[("peer0", "spring")] == CUT(20270601)
    assert ("new_route", "spring") not in caps


def test_operator_versions_need_agreement():
    cal, rs = _first_like_operator(n_peers=2)
    cal["feb"] = _cal("20270201", "20271101")
    rs.update({f"other{i}": {"term", "xmas_sat", "nyd_fri", "feb"} for i in range(2)})
    rs["1"] = {"nyd_fri"}  # half the routes moved on 3 Jan, half on 1 Feb: no clear next version
    caps = version_end_caps(rs, cal, {}, route_operator={r: "FSYO" for r in rs})
    assert ("1", "nyd_fri") not in caps


def test_bounded_later_version_only_suppresses_its_own_period():
    # Bug 6: TXC resumes the base timetable after a newer version with an end date.
    cal = {"base": _cal("20261127", "20270827"), "xmas": _cal("20261220", "20270102")}
    caps = version_end_caps({"r": {"base", "xmas"}}, cal, {})
    assert caps == {("r", "base"): ((20261220, 20270102, ALL_DAYS),)}
    assert _runs(cal, {}, caps, "r", "base", 20261219)
    assert not any(_runs(cal, {}, caps, "r", "base", shift(20261220, k)) for k in range(14))
    assert _runs(cal, {}, caps, "r", "base", 20270103) and _runs(cal, {}, caps, "r", "base", 20270604)
    # A later open-ended version still ends it for good.
    cal["jan"] = _cal("20270110", "20271010")
    caps = version_end_caps({"r": {"base", "xmas", "jan"}}, cal, {})
    assert caps[("r", "base")] == ((20261220, 20270102, ALL_DAYS), (20270110, FOREVER, ALL_DAYS))
    assert _runs(cal, {}, caps, "r", "base", 20270105) and not _runs(cal, {}, caps, "r", "base", 20270111)


def test_protected_dates_survive_blocked_periods():
    cal = {"base": _cal("20261127", "20270827")}
    start, end, rows = service_rows(cal["base"], {20261231: 1, 20261225: 2}, ((20261220, 20270102, ALL_DAYS),),
                                    20261130, {20261231})
    assert (start, end) == (20261127, 20270827)
    assert rows[20261231] == 1 and rows[20261225] == 2 and rows[20261221] == 2 and 20270103 not in rows


def _journeys(route: str, sid: str, n: int, first: int = 6 * 3600, step: int = 1800, stops=("a", "b")):
    return {(route, sid): {(stops, first + step * k) for k in range(n)}}


def test_concurrent_add_on_does_not_cut_the_main_timetable():
    # Bug 7: new school-day extras from 4 Jan, published as a separate open-ended service.
    cal = {"base": _cal("20261127", "20270827"), "extras": _cal("20270104", "20271004", "1111100")}
    j = {**_journeys("r", "base", 34), **_journeys("r", "extras", 3, first=8 * 3600 + 900, stops=("a", "s", "b"))}
    counts = {k: len(v) for k, v in j.items()}
    notes = []
    caps = version_end_caps({"r": {"base", "extras"}}, cal, {}, counts, j, notes=notes)
    assert caps == {} and "alongside" in notes[0]


def test_replacement_still_cuts_with_journey_data():
    cal = {"base": _cal("20261127", "20270827"), "new": _cal("20270104", "20271004")}
    # Same journeys (the usual case) ...
    j = {**_journeys("r", "base", 34), **_journeys("r", "new", 34)}
    counts = {k: len(v) for k, v in j.items()}
    assert version_end_caps({"r": {"base", "new"}}, cal, {}, counts, j) == {("r", "base"): CUT(20270104)}
    # ... or every journey retimed, but a comparable service level.
    j = {**_journeys("r", "base", 34), **_journeys("r", "new", 30, first=6 * 3600 + 600, step=2000)}
    counts = {k: len(v) for k, v in j.items()}
    assert version_end_caps({"r": {"base", "new"}}, cal, {}, counts, j) == {("r", "base"): CUT(20270104)}
    # A one-day special on other days (First's Christmas versions of 20A) is a replacement too.
    cal = {"sat": _cal("20261220", "20270920", "0000010"), "fri": _cal("20261227", "20270927", "0000100")}
    j = {**_journeys("r", "sat", 12), **_journeys("r", "fri", 11, first=7 * 3600)}
    counts = {k: len(v) for k, v in j.items()}
    assert version_end_caps({"r": {"sat", "fri"}}, cal, {}, counts, j) == {("r", "sat"): CUT(20261227)}


def test_newer_school_date_list_replaces_the_older_one():
    j = {("r", "old_mon_thu"): {(("s1", "s2"), 27000)}, ("r", "old_fri"): {(("s1", "s2"), 27000)},
         ("r", "new_mon_thu"): {(("s1", "s2"), 27000)}, ("r", "other"): {(("s9",), 30000)}}
    exc = {"old_mon_thu": {20261130: 1, 20270104: 1, 20270105: 1},
           "old_fri": {20261127: 1, 20270108: 1},
           "new_mon_thu": {20270104: 1, 20270105: 1},
           "other": {20270104: 1}}               # different journeys: not a replacement
    caps = date_list_caps({"r": set(exc)}, {}, exc, j)
    assert caps == {("r", "old_mon_thu"): ((20270104, 20270105, 0b11),)}  # Fridays share no days, so they stay
    assert not _runs({}, exc, caps, "r", "old_mon_thu", 20270104)
    assert _runs({}, exc, caps, "r", "old_mon_thu", 20261130)


def test_short_school_list_only_replaces_its_own_days():
    # Bug 8: an exam-week list sharing journeys with the term list must not end the term.
    term = {d: 1 for d in _weekdays("2027-01-04", "2027-03-26")}
    exams = {d: 1 for d in _weekdays("2027-02-01", "2027-02-05") if d != 20270203}
    exc = {"term": term, "exams": exams}
    j = {("r", "term"): {(("s1", "s2"), 27000), (("s2", "s1"), 55000)}, ("r", "exams"): {(("s1", "s2"), 27000)}}
    caps = date_list_caps({"r": {"term", "exams"}}, {}, exc, j)
    assert caps == {("r", "term"): ((20270201, 20270205, 0b11011),)}
    assert not _runs({}, exc, caps, "r", "term", 20270201)
    assert _runs({}, exc, caps, "r", "term", 20270203)  # not an exam-week weekday: term list stands
    assert _runs({}, exc, caps, "r", "term", 20270208) and _runs({}, exc, caps, "r", "term", 20270326)


# --- the same timetable from feeds published on different dates ---------------

def _school_feed():
    """First's Sheffield school buses: a lists-only route whose autumn (22 Nov version) and
    spring (3 Jan version) date lists both list the spring term; the versions' calendars on
    another route share the lists' shapes."""
    term = [d for d in _weekdays("2026-11-30", "2027-03-26") if not 20261219 <= d <= 20270103]
    hols = {20261224: 2, 20261225: 2, 20261228: 2, 20261231: 2, 20270101: 2, 20270326: 2}
    cal = {"base": _cal("20261127", "20270827", "1111100"), "jan": _cal("20270103", "20271003", "1111100")}
    exc = {"old": {**{d: 1 for d in term}, **hols},
           "new": {**{d: 1 for d in term if d >= 20270104}, 20270326: 2}}
    rs = {"X": {"base", "jan"}, "765": {"old", "new"}}
    journeys = {("X", "base"): {(("a", "b"), 25200)}, ("X", "jan"): {(("a", "b"), 25200)},
                ("765", "old"): {(("s", "t"), 28800)}, ("765", "new"): {(("s", "t"), 28800)}}
    shapes = {"base": {"sh_nov"}, "old": {"sh_nov"}, "jan": {"sh_jan"}, "new": {"sh_jan"}}
    versions = {"base": 20261127, "old": 20261127, "jan": 20270103, "new": 20270103}
    return dict(rs=rs, cal=cal, exc=exc, journeys=journeys, shapes=shapes, versions=versions)


def _doncaster_feed():
    """First Doncaster: Sunday versions from 22 Nov, 21 Dec, 28 Dec and 4 Jan, plus the 21 Dec
    version's Christmas weekdays as a date list (sharing its shapes)."""
    cal = {"nov": _cal("20261127", "20270827", "0000001"), "dec21": _cal("20261221", "20270921", "0000001"),
           "dec28": _cal("20261228", "20270928", "0000001"), "jan": _cal("20270104", "20271004", "0000001")}
    exc = {"xmas_days": {20261222: 1, 20261223: 1, 20261229: 1, 20261230: 1, 20261225: 2},
           "dec28_days": {20261229: 1, 20261230: 1}}
    rs = {"X3": set(cal) | {"xmas_days", "dec28_days"}}
    journeys = {("X3", s): {(("d", "e"), 30000 + 60 * i)} for i, s in enumerate(sorted(rs["X3"]))}
    journeys[("X3", "dec28_days")] = journeys[("X3", "xmas_days")]  # same journeys, newer version
    shapes = {"nov": {"n"}, "dec21": {"d21"}, "xmas_days": {"d21"}, "dec28": {"d28"}, "dec28_days": {"d28"},
              "jan": {"j"}}
    versions = {"nov": 20261127, "dec21": 20261221, "xmas_days": 20261221, "dec28": 20261228,
                "dec28_days": 20261228, "jan": 20270104}
    return dict(rs=rs, cal=cal, exc=exc, journeys=journeys, shapes=shapes, versions=versions)


def _published(feed: dict, day: int, realistic: bool) -> dict:
    """`feed` as BODS would publish it on `day`: exceptions before it are gone; realistically
    also versions superseded by one that has started are gone, and starts move up to `day`
    (keeping their end dates)."""
    cal = {s: dict(c) for s, c in feed["cal"].items()}
    exc = {s: {d: t for d, t in e.items() if d >= day} for s, e in feed["exc"].items()}
    rs = {r: set(sids) for r, sids in feed["rs"].items()}
    if realistic:
        for r, sids in rs.items():
            started = [feed["versions"][s] for s in sids if feed["versions"][s] <= day]
            rs[r] = {s for s in sids if feed["versions"][s] >= max(started, default=0)}
        for c in cal.values():
            c["start_date"] = str(max(int(c["start_date"]), day))
    live = set().union(*rs.values())
    cal = {s: c for s, c in cal.items() if s in live}
    return dict(feed, rs=rs, cal=cal, exc=exc)


def _running(feed: dict, days: list[int]) -> dict[int, Counter]:
    """Journeys running on each day, per route, after the cut-offs (the app's rule)."""
    cal, exc, rs = feed["cal"], feed["exc"], feed["rs"]
    counts = {k: len(v) for k, v in feed["journeys"].items()}
    feed_start = min([*(int(c["start_date"]) for c in cal.values()), *(d for e in exc.values() for d in e)])
    blocked = cut_offs(rs, cal, exc, counts, feed["journeys"],
                       {s: h for s, h in feed["shapes"].items() if any(s in v for v in rs.values())},
                       feed_start, {r: "FSYO" for r in rs})
    out = {}
    for day in days:
        n = Counter()
        for r, sids in rs.items():
            for s in sids:
                if _runs(cal, exc, blocked, r, s, day, since=min(days)):
                    n.update((r, j) for j in feed["journeys"][(r, s)])
        out[day] = n
    return out


@pytest.mark.parametrize("make", [_school_feed, _doncaster_feed])
def test_cut_offs_do_not_depend_on_the_feed_date(make):
    feed = make()
    later = [d for d in (shift(20261228, k) for k in range(60))]
    reference = _running(feed, later)
    for day, realistic in [(20261227, False), (20261227, True), (20270104, False), (20270104, True)]:
        days = [d for d in later if d >= day]
        got = _running(_published(feed, day, realistic), days)
        assert got == {d: reference[d] for d in days}, (day, realistic)
    assert all(c[k] <= 1 for c in reference.values() for k in c)  # never two copies of a journey


def test_school_lists_ordered_without_shapes():
    # No shared shapes: the old list's holiday removals still show it started before the new one.
    feed = _school_feed()
    feed["shapes"] = {}
    days = _weekdays("2027-01-04", "2027-01-29")
    for day in (20261127, 20261227):
        got = _running(_published(feed, day, False), days)
        assert all(c[("765", (("s", "t"), 28800))] == 1 for c in got.values())


def test_version_moved_to_the_feed_start_is_still_open_ended():
    # Should BODS keep the original end (start + 9 months) when it moves a started version's
    # start up to the feed's first day, the version still counts as open-ended.
    moved = _cal("20261227", "20270921")              # started 21 Dec, published on 27 Dec
    assert open_ended(moved, feed_start=20261227)
    assert not open_ended(moved)                     # without knowing the feed start
    assert not open_ended(_cal("20261227", "20270723"), feed_start=20261227)  # operator's own end


def test_shape_version_starts():
    cal = {"a": _cal("20261127", "20270827"), "b": _cal("20270103", "20271003")}
    shapes = {"a": {"1"}, "b": {"2"}, "la": {"1"}, "lb": {"3"}, "lb2": {"3", "2"}, "mixed": {"1", "2"}}
    hints = shape_version_starts(shapes, cal)
    assert hints["la"] == 20261127 and hints["lb"] == 20270103 and hints["lb2"] == 20270103
    assert "mixed" not in hints  # shapes of two versions: no answer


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


def test_bank_holiday_tables_agree():
    """build_db (TXC codes) and check_db (look-ahead) keep separate holiday tables."""
    import build_db
    import check_db
    for year in range(2018, 2045):
        txc = {d for code, d in build_db.bank_holidays(year).items()
               if d and code not in ("ChristmasEve", "NewYearsEve")}
        look = {d for d, (_, name) in check_db.bank_holidays(year).items()
                if d.year == year and name not in check_db.ONE_OFF.values()}
        assert txc == look, year


@needs_db
def test_city_centre_stop_has_departures_from_both_operators(db):
    stop = db.execute("SELECT id FROM stops WHERE atco = '370022871'").fetchone()  # Church St/High St HS4
    assert stop, "Church Street/High Street HS4 missing"
    built_for = dt.date.fromisoformat(db.execute("SELECT value FROM meta WHERE key='built_for'").fetchone()[0])
    # next ordinary weekday on or after the build date (not a bank holiday or 24/31 Dec), 08:00-20:00
    import check_db
    day = built_for
    while day.weekday() > 4 or check_db.holiday(day) or (day.month, day.day) in ((12, 24), (12, 31)):
        day += dt.timedelta(days=1)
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
