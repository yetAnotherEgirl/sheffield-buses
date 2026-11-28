#!/usr/bin/env python3
"""A schematic (tube-map style) live bus map for the terminal.

The busiest routes are drawn as straight horizontal, vertical and 45-degree
lines between stations, with the city centre enlarged. Lines are made of
braille dots (2x4 per character), so diagonals are true 45 degrees. Buses
appear as squares on their line.

It reads the snapshots that tools/record_live.py saves, so it makes no
requests of its own:

    python3 tools/schematic_map.py                       # follow the newest recording as it's made
    python3 tools/schematic_map.py --replay recordings/2026-11-27_1600 --speed 20
    python3 tools/schematic_map.py --lines 6             # fewer routes, less crowded
    python3 tools/schematic_map.py --thin                # 1-dot lines instead of 2
"""
from __future__ import annotations

import argparse
import bisect
import datetime as dt
import gzip
import math
import shutil
import os
import select
import signal
import sqlite3
import struct
import sys
import time
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path

CENTRE = (53.3811, -1.4701)  # Sheffield city centre
KM_PER_DEG = 111.32
KX = math.cos(math.radians(CENTRE[0]))
FISHEYE = 0.55  # < 1 enlarges the centre, squashes the edges
STATION_MERGE_M = 250  # stops closer than this become one station
SPACING_KM = 2.5  # keep a bend point at least this often, to keep a line's shape
NAME_MERGE_KM = 1.2  # stations with the same name closer than this are one station
# Line colours (24-bit) in the style of the user's desktop bar: the bar's
# five hues first (busiest routes), then five more hues at the same kind of
# saturation, all dark enough to show on a cream background.
PALETTE = [
    (0x1B, 0xA7, 0x7D),  # green
    (0x28, 0x77, 0xB8),  # blue
    (0xDF, 0x54, 0x2A),  # coral
    (0xEC, 0x9C, 0x13),  # amber
    (0xDF, 0x49, 0x5D),  # rose
    (0x75, 0x40, 0xBF),  # violet
    (0x7F, 0x9D, 0x25),  # olive
    (0x1B, 0x94, 0xA7),  # teal
    (0x9F, 0x38, 0x85),  # plum
    (0x37, 0x9E, 0x2E),  # leaf
]
# Text, markers and bars use the terminal's own colours so they suit any theme.
DEFAULT = "\x1b[0m"
BOLD = "\x1b[0;1m"
SIRI = "{http://www.siri.org.uk/siri}"
CENTRE_RADIUS_KM = 1.0  # ring drawn around the city centre (about the inner ring road)
C_CENTRE = (0xC8, 0x90, 0x30)  # gold
TINT = 0.28  # how much of a line's colour goes into the band behind it
FALLBACK_BG = (0xF6, 0xEC, 0xD9)  # cream, if the terminal won't say what its background is

BRAILLE = ((0x01, 0x08), (0x02, 0x10), (0x04, 0x20), (0x40, 0x80))  # [dot y][dot x]


def terminal_background() -> tuple[int, int, int]:
    """Asks the terminal for its background colour (OSC 11). Most modern
    terminals answer; if not, falls back to cream."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return FALLBACK_BG
    import termios
    import tty

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        sys.stdout.write("\x1b]11;?\x1b\\")
        sys.stdout.flush()
        reply = b""
        while select.select([fd], [], [], 0.3)[0]:
            reply += os.read(fd, 64)
            if reply.endswith((b"\x07", b"\x1b\\")):
                break
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
    try:  # e.g. ESC ]11;rgb:f6f6/ecec/d9d9 ESC \
        parts = reply.decode().split("rgb:")[1].rstrip("\x07\x1b\\").split("/")
        return tuple(int(p[:2], 16) for p in parts[:3])  # type: ignore[return-value]
    except (IndexError, ValueError):
        return FALLBACK_BG


def blend(c: tuple[int, int, int], base: tuple[int, int, int], amount: float) -> tuple[int, int, int]:
    return tuple(round(a * amount + b * (1 - amount)) for a, b in zip(c, base))  # type: ignore[return-value]


def bg(c: tuple[int, int, int]) -> str:
    return f"\x1b[48;2;{c[0]};{c[1]};{c[2]}m"


def km_xy(lat: float, lon: float) -> tuple[float, float]:
    return (lon - CENTRE[1]) * KX * KM_PER_DEG, (lat - CENTRE[0]) * KM_PER_DEG


def fg(c: int | tuple[int, int, int], bold: bool = False) -> str:
    code = f"38;2;{c[0]};{c[1]};{c[2]}" if isinstance(c, tuple) else f"38;5;{c}"
    return f"\x1b[0;{'1;' if bold else ''}{code}m"


# --- network --------------------------------------------------------------

class Line:
    def __init__(self, route_id: int, name: str, noc: str, trips: int):
        self.route_id, self.name, self.noc, self.trips = route_id, name, noc, trips
        self.colour: int | tuple[int, int, int] = 250
        self.shape_xy: list[tuple[float, float]] = []  # km
        self.shape_cum: list[float] = []  # metres along
        self.stops: list[tuple[int, float]] = []  # (station id, metres along) for every stop
        self.key: list[tuple[int, float]] = []  # stations and bend points the line is drawn through
        self.paths: list[list[tuple[int, int]]] = []  # braille dots between consecutive key stops


class Station:
    def __init__(self, sid: int, x: float, y: float, name: str):
        self.id, self.x, self.y, self.name = sid, x, y, name
        self.lines: set[int] = set()
        self.cell: tuple[int, int] | None = None
        self.terminus = False
        self.junction = False

    @property
    def shown(self) -> bool:
        """Drawn as a station (not just a bend in a line)."""
        return self.terminus or self.junction


def short_name(name: str, locality: str | None) -> str:
    if locality and "centre" not in locality.lower():
        return locality
    base = name.split("/")[0].strip()
    for junk in (" Interchange", " Intc", " Stand", " Bus Station"):
        if base.endswith(junk) and len(base) > len(junk) + 3:
            base = base[: -len(junk)] + (" Intc" if "Inter" in junk or "Intc" in junk else "")
    return base


def load_network(db_path: Path, max_lines: int):
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    # Busiest routes first, taking each operator in turn; routes that mostly
    # repeat corridors already chosen are skipped below.
    ranked = db.execute("""
        SELECT r.id, r.short_name, a.noc, count(t.id) AS n FROM routes r
        JOIN agencies a ON a.id = r.agency_id JOIN patterns p ON p.route_id = r.id
        JOIN trips t ON t.pattern_id = p.id
        GROUP BY r.id ORDER BY n DESC""").fetchall()
    per_op: dict[str, list] = defaultdict(list)
    for row in ranked:
        per_op[row[2]].append(row)
    routes = [r for group in zip(*per_op.values()) for r in group]

    stations: list[Station] = []
    stop_station: dict[int, int] = {}

    def station_for(stop_id: int, lat: float, lon: float, name: str, locality: str | None) -> int:
        if stop_id in stop_station:
            return stop_station[stop_id]
        x, y = km_xy(lat, lon)
        label = short_name(name, locality)
        for st in stations:
            d = math.hypot(st.x - x, st.y - y)
            if d * 1000 < STATION_MERGE_M or (st.name == label and d < NAME_MERGE_KM):
                stop_station[stop_id] = st.id
                return st.id
        st = Station(len(stations), x, y, label)
        stations.append(st)
        stop_station[stop_id] = st.id
        return st.id

    lines: list[Line] = []
    covered: set[int] = set()
    for rid, name, noc, n in routes:
        if len(lines) >= max_lines:
            break
        pat = db.execute("""SELECT p.id, p.shape_id FROM patterns p JOIN trips t ON t.pattern_id = p.id
            WHERE p.route_id = ? AND p.shape_id IS NOT NULL GROUP BY p.id ORDER BY count(*) DESC LIMIT 1""",
                         (rid,)).fetchone()
        if not pat:
            continue
        rows = db.execute("""SELECT s.id, s.lat, s.lon, s.name, s.locality, s.in_area, ps.dist
            FROM pattern_stops ps JOIN stops s ON s.id = ps.stop_id
            WHERE ps.pattern_id = ? ORDER BY ps.idx""", (pat[0],)).fetchall()
        in_area = [r for r in rows if r[5]]
        if len(in_area) < 6:
            continue
        sids = [station_for(r[0], r[1], r[2], r[3], r[4]) for r in in_area]
        new = set(sids) - covered
        if lines and len(new) < 0.35 * len(set(sids)):
            continue  # mostly duplicates an existing line
        covered |= set(sids)
        line = Line(rid, name, noc, n)
        blob = db.execute("SELECT points FROM shapes WHERE id = ?", (pat[1],)).fetchone()[0]
        line.shape_xy = [km_xy(a / 1e5, b / 1e5) for a, b in struct.iter_unpack("<ii", blob)]
        cum = [0.0]
        for (x1, y1), (x2, y2) in zip(line.shape_xy, line.shape_xy[1:]):
            cum.append(cum[-1] + math.hypot(x2 - x1, y2 - y1) * 1000)
        line.shape_cum = cum
        line.stops = [(sid, r[6] or 0.0) for sid, r in zip(sids, in_area)]
        lines.append(line)
    db.close()

    for i, line in enumerate(lines):
        line.colour = PALETTE[i % len(PALETTE)]
        for sid, _ in line.stops:
            stations[sid].lines.add(i)

    # Line ends and junctions (where the set of lines changes) are stations;
    # extra bend points keep long stretches roughly the right shape.
    for line in lines:
        for end in (line.stops[0][0], line.stops[-1][0]):
            stations[end].terminus = True
        key: list[tuple[int, float]] = []
        last_km, last_set = -1e9, None
        for j, (sid, dist) in enumerate(line.stops):
            st = stations[sid]
            junction = len(st.lines) > 1 and st.lines != last_set
            if j in (0, len(line.stops) - 1) or junction or (dist / 1000 - last_km) >= SPACING_KM:
                if not key or key[-1][0] != sid:
                    key.append((sid, dist))
                    last_km = dist / 1000
                    if junction:
                        st.junction = True
            last_set = st.lines
        line.key = key
    return lines, stations


# --- layout ---------------------------------------------------------------

def fisheye(x: float, y: float, r_max: float) -> tuple[float, float]:
    r = math.hypot(x, y)
    if r == 0:
        return 0.0, 0.0
    k = r_max * (r / r_max) ** FISHEYE / r
    return x * k, y * k


def octilinear(a: tuple[int, int], b: tuple[int, int]) -> list[tuple[int, int]]:
    """Dots from a to b: diagonal first, then straight. Always built from the
    smaller end so two lines between the same stations share one path."""
    flip = b < a
    if flip:
        a, b = b, a
    (x, y), (x1, y1) = a, b
    cells = [(x, y)]
    while (x, y) != (x1, y1):
        dx, dy = x1 - x, y1 - y
        sx = (dx > 0) - (dx < 0)
        sy = (dy > 0) - (dy < 0)
        if dx and dy:
            x, y = x + sx, y + sy
        elif dx:
            x += sx
        else:
            y += sy
        cells.append((x, y))
    return cells[::-1] if flip else cells


def layout(lines: list[Line], stations: list[Station], cols: int, rows: int) -> tuple[float, float, float]:
    """Places stations and routes lines. Returns the city-centre ring as
    (centre x, centre y, radius) in braille dots."""
    used = [st for st in stations if any(st.id == k[0] for line in lines for k in line.key)]
    r_max = max(math.hypot(st.x, st.y) for st in used) or 1.0
    pts = {st.id: fisheye(st.x, st.y, r_max) for st in used}
    xs = [p[0] for p in pts.values()]
    ys = [p[1] for p in pts.values()]
    span_x, span_y = (max(xs) - min(xs)) or 1, (max(ys) - min(ys)) or 1
    # Terminal cells are about twice as tall as wide.
    sy = min((rows - 3) / span_y, (cols - 3) / (2 * span_x))
    sx = 2 * sy
    off_x = (cols - span_x * sx) / 2
    off_y = (rows - span_y * sy) / 2
    taken: dict[tuple[int, int], int] = {}
    for st in sorted(used, key=lambda s: -len(s.lines)):  # interchanges get first pick
        px, py = pts[st.id]
        cell = (int(round(off_x + (px - min(xs)) * sx)), int(round(off_y + (max(ys) - py) * sy)))
        # Nudge apart stations that land on the same cell.
        for ring in range(4):
            options = [(cell[0] + dx, cell[1] + dy) for dx in range(-ring, ring + 1) for dy in range(-ring, ring + 1)]
            free = [c for c in options if c not in taken and 0 <= c[0] < cols and 0 <= c[1] < rows]
            if free:
                cell = min(free, key=lambda c: (c[0] - cell[0]) ** 2 + (c[1] - cell[1]) ** 2)
                break
        st.cell = cell
        taken[cell] = st.id
    def dot(st: Station) -> tuple[int, int]:  # middle of the station's character cell
        return st.cell[0] * 2, st.cell[1] * 4 + 1

    for line in lines:
        line.paths = [octilinear(dot(stations[a]), dot(stations[b])) for (a, _), (b, _) in zip(line.key, line.key[1:])]

    # The centre is the origin of the fisheye; dots are square, so one radius works both ways.
    cx = (off_x + (0 - min(xs)) * sx) * 2 + 1
    cy = (off_y + (max(ys) - 0) * sy) * 4 + 2
    r = fisheye(CENTRE_RADIUS_KM, 0, r_max)[0] * sy * 4
    return cx, cy, r


# --- buses ----------------------------------------------------------------

def read_snapshot(path: Path):
    """(time, [(lat, lon, operator, line name)]) for buses seen in the last 2 minutes."""
    root = ET.fromstring(gzip.decompress(path.read_bytes()))
    stamp = root.findtext(f".//{SIRI}ResponseTimestamp")
    now = dt.datetime.fromisoformat(stamp) if stamp else dt.datetime.now(dt.timezone.utc)
    out = []
    for act in root.iter(f"{SIRI}VehicleActivity"):
        try:
            if (now - dt.datetime.fromisoformat(act.findtext(f"{SIRI}RecordedAtTime"))).total_seconds() > 120:
                continue
            mvj = act.find(f"{SIRI}MonitoredVehicleJourney")
            loc = mvj.find(f"{SIRI}VehicleLocation")
            name = mvj.findtext(f"{SIRI}PublishedLineName") or mvj.findtext(f"{SIRI}LineRef") or ""
            out.append((float(loc.findtext(f"{SIRI}Latitude")), float(loc.findtext(f"{SIRI}Longitude")),
                        mvj.findtext(f"{SIRI}OperatorRef") or "", name.strip().upper()))
        except (AttributeError, TypeError, ValueError):
            continue
    return now.astimezone(), out


def along_line(line: Line, x: float, y: float) -> float | None:
    """Metres along the line's shape nearest to (x, y) km, if within 150 m."""
    best, best_d = None, 0.15
    pts = line.shape_xy
    for i in range(len(pts) - 1):
        (x1, y1), (x2, y2) = pts[i], pts[i + 1]
        dx, dy = x2 - x1, y2 - y1
        seg2 = dx * dx + dy * dy
        t = 0.0 if seg2 == 0 else max(0.0, min(1.0, ((x - x1) * dx + (y - y1) * dy) / seg2))
        d = math.hypot(x - x1 - t * dx, y - y1 - t * dy)
        if d < best_d:
            best_d, best = d, line.shape_cum[i] + t * (line.shape_cum[i + 1] - line.shape_cum[i])
    return best


def bus_cell(line: Line, along: float) -> tuple[int, int] | None:
    for k in range(len(line.key) - 1):
        d0, d1 = line.key[k][1], line.key[k + 1][1]
        if d0 <= along <= d1:
            path = line.paths[k]
            frac = 0.0 if d1 <= d0 else (along - d0) / (d1 - d0)
            x, y = path[min(len(path) - 1, int(round(frac * (len(path) - 1))))]
            return x // 2, y // 4
    return None


# --- drawing --------------------------------------------------------------

def render(lines, stations, buses, status: str, cols: int, rows: int, thick: bool = True,
           centre: tuple[float, float, float] | None = None, term_bg: tuple[int, int, int] = FALLBACK_BG) -> str:
    map_rows = rows - 3
    bits: dict[tuple[int, int], int] = defaultdict(int)
    colour: dict[tuple[int, int], int] = {}

    def plot(x: int, y: int, c: int) -> None:
        if x < 0 or y < 0:
            return
        cell = (x >> 1, y >> 2)
        bits[cell] |= BRAILLE[y & 3][x & 1]
        colour.setdefault(cell, c)  # where lines share a cell, the busier line's colour shows

    for line in lines:
        for path in line.paths:
            for (x0, y0), (x1, y1) in zip(path, path[1:] or path):
                plot(x0, y0, line.colour)
                if thick:  # second dot beside the line, across its direction
                    if y1 == y0:
                        plot(x0, y0 + 1, line.colour)
                    else:
                        plot(x0 + 1, y0, line.colour)
            if path:
                plot(*path[-1], line.colour)

    if centre:  # dashed ring, drawn after the lines so their colours win where they cross
        cx, cy, r = centre
        steps = max(24, int(2 * math.pi * r))
        for i in range(steps):
            if i % 4 < 2:  # dash pattern: two dots on, two off
                a = 2 * math.pi * i / steps
                plot(int(round(cx + r * math.cos(a))), int(round(cy + r * math.sin(a))), C_CENTRE)

    # Route cells get a pale wash of the line's colour behind the dots, so each
    # route reads as a coloured band; the ring stays plain dots.
    band: dict[tuple[int, int], str] = {
        cell: bg(blend(c, term_bg, TINT)) for cell, c in colour.items() if c != C_CENTRE
    }
    grid: dict[tuple[int, int], tuple[str, str]] = {
        cell: (chr(0x2800 + b), fg(colour[cell], True) + band.get(cell, "")) for cell, b in bits.items()
    }

    labels: set[tuple[int, int]] = set()
    if centre:  # name the ring just above it
        cx, cy, r = centre
        text = "CITY CENTRE"
        lx, ly = int(cx / 2) - len(text) // 2, int((cy - r) / 4) - 1
        span = [(lx + i, ly) for i in range(len(text))]
        if ly >= 0 and lx >= 0 and all(c not in grid for c in span):
            for c, ch in zip(span, text):
                grid[c] = (ch, fg(C_CENTRE, True))
                labels.add(c)

    for st in sorted((s for s in stations if s.cell and s.shown), key=lambda s: -len(s.lines)):
        inter = len(st.lines) > 1
        mark = ("◉", BOLD) if inter else ("●", fg(lines[next(iter(st.lines))].colour, True))
        grid[st.cell] = (mark[0], mark[1] + band.get(st.cell, ""))
    # Name stations where there's room, busiest interchanges first.
    for st in sorted((s for s in stations if s.cell and s.shown), key=lambda s: (-len(s.lines), not s.terminus)):
        x, y = st.cell
        text = st.name[:18]
        for lx, ly in ((x + 2, y), (x - len(text) - 1, y), (x - len(text) // 2, y - 1), (x - len(text) // 2, y + 1)):
            span = [(lx + i, ly) for i in range(len(text))]
            in_bounds = lx >= 0 and lx + len(text) <= cols and 0 <= ly < map_rows
            # The label and a one-cell gap either side must be empty.
            clear = all(c not in grid and c not in labels for c in [*span, (lx - 1, ly), (lx + len(text), ly)])
            if in_bounds and clear:
                for c, ch in zip(span, text):
                    grid[c] = (ch, DEFAULT)
                    labels.add(c)
                break

    shown = 0
    for cell in buses:
        if cell in grid and cell not in labels:
            grid[cell] = ("■", BOLD + band.get(cell, ""))  # bold square in the text colour, on the line's band
            shown += 1

    out = ["\x1b[H"]
    for y in range(map_rows):
        row, last = [], None
        for x in range(cols):
            ch, style = grid.get((x, y), (" ", "\x1b[0m"))
            if style != last:
                row.append(style)
                last = style
            row.append(ch)
        out.append("".join(row) + "\x1b[0m\x1b[K\n")
    legend, width = [], 0
    for line in lines:
        item = f"{fg(line.colour, True)}━━\x1b[0m {line.name}{'ᶠ' if line.noc == 'FSYO' else 'ˢ'}  "
        legend.append(item)
        width += len(line.name) + 6
        if width > cols - 12:
            break
    out.append(" " + "".join(legend) + f"{BOLD}■\x1b[0m bus  {BOLD}◉\x1b[0m interchange\x1b[K\n")
    out.append("\x1b[2m ᶠ First  ˢ Stagecoach\x1b[0m\x1b[K\n")
    out.append(f"\x1b[0;7m {status} · {shown} buses on these lines \x1b[K\x1b[0m")
    return "".join(out)


# --- main -----------------------------------------------------------------

def snapshot_offsets(files: list[Path]) -> list[float]:
    """Seconds from the first snapshot to each one, from their HHMMSS file names (wrapping past midnight).
    Falls back to 15 s apart for any name that isn't a time."""
    out: list[float] = []
    prev = None
    day = 0
    for i, f in enumerate(files):
        name = f.name.split(".")[0]
        if len(name) == 6 and name.isdigit():
            secs = int(name[:2]) * 3600 + int(name[2:4]) * 60 + int(name[4:])
            if prev is not None and secs < prev:
                day += 86400
            prev = secs
            t = secs + day
        else:
            t = (out[-1] + 15 if out else 0) if i else 0
        out.append(t)
    return [t - out[0] for t in out] if out else out


def newest_recording(root: Path) -> Path | None:
    dirs = sorted(d for d in root.glob("*") if (d / "timetable.sqlite").exists())
    return dirs[-1] if dirs else None


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--replay", type=Path, help="play back a finished recording instead of following the newest one")
    p.add_argument("--speed", type=float, default=10,
                   help="replay speed as a multiple of real time (default 10x; 3600 = 1 hour per second). "
                        "Frames are skipped when they can't be drawn fast enough")
    p.add_argument("--lines", type=int, default=len(PALETTE),
                   help=f"how many routes to draw (default {len(PALETTE)}, one per colour; more will repeat colours)")
    p.add_argument("--thin", action="store_true", help="draw lines 1 dot wide instead of 2")
    p.add_argument("--once", action="store_true", help="draw one frame and exit (for testing)")
    a = p.parse_args()

    rec = a.replay or newest_recording(Path(__file__).resolve().parents[1] / "recordings")
    if rec is None or not (rec / "timetable.sqlite").exists():
        sys.exit("No recording found. Start tools/record_live.py first, or pass --replay <folder>.")
    lines, stations = load_network(rec / "timetable.sqlite", a.lines)
    term_bg = terminal_background()
    by_name = {(l.noc, l.name.upper()): l for l in lines}

    def bus_cells(snapshot: Path):
        when, vehicles = read_snapshot(snapshot)
        cells = []
        for lat, lon, op, name in vehicles:
            line = by_name.get((op, name))
            if not line:
                continue
            along = along_line(line, *km_xy(lat, lon))
            if along is not None and (c := bus_cell(line, along)):
                cells.append(c)
        return when, cells

    size = None
    centre = None

    def frame(snapshot: Path, label: str) -> str:
        nonlocal size, centre
        cols, rows = shutil.get_terminal_size((110, 45))
        if size != (cols, rows):
            size = (cols, rows)
            centre = layout(lines, stations, cols, rows)
        when, cells = bus_cells(snapshot)
        return render(lines, stations, cells, f"{when:%H:%M:%S}  {label}", cols, rows, thick=not a.thin, centre=centre,
                      term_bg=term_bg)

    # Files are named HHMMSS; ones earlier than the session's start time (folder YYYY-MM-DD_HHMM) are past midnight.
    hhmm = rec.name.rpartition("_")[2]
    started = hhmm + "00" if len(hhmm) == 4 and hhmm.isdigit() else ""  # renamed folder: plain name order
    snaps = lambda: sorted((rec / "snapshots").glob("*.xml.gz"),  # noqa: E731
                           key=lambda f: (f.name[:6] < started, f.name))
    if a.once:
        files = snaps()
        sys.stdout.write(frame(files[-1], "single frame") if files else "no snapshots yet\n")
        return

    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)
    sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b[2J")
    try:
        if a.replay:
            files = snaps()
            offsets = snapshot_offsets(files)
            # Play against a clock: show the newest snapshot that is due, skipping any we were too slow to draw.
            start = time.monotonic()
            shown = -1
            while not stopping and files:
                due = bisect.bisect_right(offsets, (time.monotonic() - start) * a.speed) - 1
                if due > shown:
                    shown = due
                    skipped = f" · skipping frames" if due < len(files) - 1 and \
                        (time.monotonic() - start) * a.speed >= offsets[due + 1] else ""
                    sys.stdout.write(frame(files[shown], f"replay {shown + 1}/{len(files)} at {a.speed:g}x{skipped}"
                                                         " · Ctrl-C to stop"))
                    sys.stdout.flush()
                if shown == len(files) - 1:
                    break
                wait = start + offsets[shown + 1] / a.speed - time.monotonic()
                if wait > 0:
                    time.sleep(min(wait, 0.05))
        else:
            shown = None
            while not stopping:
                files = snaps()
                if files and (files[-1] != shown or size != tuple(shutil.get_terminal_size((110, 45)))):
                    shown = files[-1]
                    sys.stdout.write(frame(shown, f"following {rec.name} · Ctrl-C to stop"))
                    sys.stdout.flush()
                time.sleep(1)
    finally:
        sys.stdout.write("\x1b[0m\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
