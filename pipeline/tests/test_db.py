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
from build_db import project_stops, simplify  # noqa: E402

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
