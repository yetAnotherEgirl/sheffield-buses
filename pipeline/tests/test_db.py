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
from build_db import (ALL_DAYS, DAY_COLS, FOREVER, date_list_caps, fix_bods_calendar,  # noqa: E402
                      project_stops, service_rows, shift, simplify, version_end_caps)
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
    rows = {r["day"]: r for r in look_ahead(db, dt.date(2026, 12, 1), 21)}
    assert rows[dt.date(2026, 12, 8)]["problems"][0].startswith("FSYO: only 0 trips")
    assert any("duplicated" in p for p in rows[dt.date(2026, 12, 15)]["problems"])
    assert rows[dt.date(2026, 12, 2)]["problems"] == []
    assert rows[dt.date(2026, 12, 10)]["problems"] == ["FSYO: no trips on route 7"]


def _cal(start: str, end: str, days: str = "1111111") -> dict:
    return {"start_date": start, "end_date": end, **dict(zip(DAY_COLS, days))}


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
