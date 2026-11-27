"""A stylised live bus map drawn in the terminal with braille characters.

Each character cell holds a 2x4 grid of braille dots, so route lines come out
far finer than with plain characters. Buses are arrows pointing the way they
are heading, coloured by operator.
"""
from __future__ import annotations

import math
import shutil
import sqlite3
import struct
import sys
from pathlib import Path

# Area shown: same box the app and recorder use.
SOUTH, WEST, NORTH, EAST = 53.30, -1.62, 53.47, -1.33
LAT0 = (SOUTH + NORTH) / 2
KX = math.cos(math.radians(LAT0))  # longitude degrees are shorter than latitude degrees here

# 256-colour palette
C_FIRST, C_STAGE = 165, 39  # bright purple, bright blue (buses)
C_FIRST_DIM, C_STAGE_DIM, C_SHARED = 54, 24, 240  # route lines
C_LABEL, C_BAR = 250, 236

LABELS = [
    (53.3811, -1.4701, "City Centre"),
    (53.4146, -1.4126, "Meadowhall"),
    (53.4036, -1.5016, "Hillsborough"),
    (53.3427, -1.3487, "Crystal Peaks"),
    (53.4302, -1.3568, "Rotherham"),
    (53.3270, -1.5380, "Dore"),
]

ARROWS = "↑↗→↘↓↙←↖"
BRAILLE = ((0x01, 0x08), (0x02, 0x10), (0x04, 0x20), (0x40, 0x80))  # [y][x] dot bits


def _fg(c: int) -> str:
    return f"\x1b[38;5;{c}m"


class LiveMap:
    def __init__(self, timetable: Path | None):
        self.routes: list[tuple[int, list[tuple[float, float]]]] = []  # (colour, points)
        if timetable and timetable.exists():
            self._load_routes(timetable)
        self._size = None
        self._base = None  # cached route layer: (bits, colours)
        self.active = False

    def _load_routes(self, path: Path) -> None:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        ops: dict[int, set[str]] = {}
        for shape, noc in db.execute("""SELECT DISTINCT p.shape_id, a.noc FROM patterns p
                JOIN routes r ON r.id = p.route_id JOIN agencies a ON a.id = r.agency_id
                WHERE p.shape_id IS NOT NULL"""):
            ops.setdefault(shape, set()).add(noc)
        for sid, blob in db.execute("SELECT id, points FROM shapes"):
            pts = [(a / 1e5, b / 1e5) for a, b in struct.iter_unpack("<ii", blob)]
            o = ops.get(sid, set())
            colour = C_SHARED if len(o) != 1 else (C_FIRST_DIM if "FSYO" in o else C_STAGE_DIM)
            self.routes.append((colour, pts))
        db.close()

    # --- screen -----------------------------------------------------------

    def start(self) -> None:
        sys.stdout.write("\x1b[?1049h\x1b[?25l")  # alternate screen, hide cursor
        sys.stdout.flush()
        self.active = True

    def stop(self) -> None:
        if self.active:
            sys.stdout.write("\x1b[0m\x1b[?25h\x1b[?1049l")
            sys.stdout.flush()
            self.active = False

    def _layout(self, cols: int, rows: int):
        """Dot-space transform that fits the area into the terminal, keeping its shape."""
        map_rows = rows - 2  # status bar
        w_dots, h_dots = cols * 2, map_rows * 4
        span_x, span_y = (EAST - WEST) * KX, NORTH - SOUTH
        scale = min(w_dots / span_x, h_dots / span_y)
        off_x = (w_dots - span_x * scale) / 2
        off_y = (h_dots - span_y * scale) / 2

        def to_dot(lat: float, lon: float) -> tuple[int, int]:
            return (int(off_x + (lon - WEST) * KX * scale), int(off_y + (NORTH - lat) * scale))

        return map_rows, w_dots, h_dots, to_dot

    def _route_layer(self, cols: int, rows: int):
        map_rows, w_dots, h_dots, to_dot = self._layout(cols, rows)
        bits = [[0] * cols for _ in range(map_rows)]
        colour = [[0] * cols for _ in range(map_rows)]

        def plot(x: int, y: int, c: int) -> None:
            if 0 <= x < w_dots and 0 <= y < h_dots:
                cy, cx = y >> 2, x >> 1
                bits[cy][cx] |= BRAILLE[y & 3][x & 1]
                old = colour[cy][cx]
                colour[cy][cx] = c if old in (0, c) else C_SHARED

        for c, pts in self.routes:
            prev = None
            for lat, lon in pts:
                cur = to_dot(lat, lon)
                if prev is not None:  # Bresenham line between consecutive points
                    (x0, y0), (x1, y1) = prev, cur
                    dx, dy = abs(x1 - x0), -abs(y1 - y0)
                    sx, sy = (1 if x0 < x1 else -1), (1 if y0 < y1 else -1)
                    err = dx + dy
                    for _ in range(4096):
                        plot(x0, y0, c)
                        if x0 == x1 and y0 == y1:
                            break
                        e2 = 2 * err
                        if e2 >= dy:
                            err += dy
                            x0 += sx
                        if e2 <= dx:
                            err += dx
                            y0 += sy
                prev = cur
        return bits, colour

    def draw(self, buses: list[tuple[float, float, str, float | None]], status: str, note: str = "") -> None:
        """buses: (lat, lon, operator code, bearing in degrees or None)."""
        cols, rows = shutil.get_terminal_size((100, 40))
        cols, rows = max(cols, 30), max(rows, 12)
        if self._size != (cols, rows):
            self._size = (cols, rows)
            self._base = self._route_layer(cols, rows)
        bits, colour = self._base
        map_rows, _, _, to_dot = self._layout(cols, rows)

        # Overlay: buses, then place names on top so they stay readable.
        over: dict[tuple[int, int], tuple[str, int, bool]] = {}
        for lat, lon, op, bearing in buses:
            x, y = to_dot(lat, lon)
            cy, cx = y >> 2, x >> 1
            if 0 <= cy < map_rows and 0 <= cx < cols:
                ch = "●" if bearing is None else ARROWS[int(((bearing % 360) + 22.5) // 45) % 8]
                over[(cy, cx)] = (ch, C_FIRST if op == "FSYO" else C_STAGE, True)
        for lat, lon, text in LABELS:
            x, y = to_dot(lat, lon)
            cy, cx = y >> 2, (x >> 1) - len(text) // 2
            for i, ch in enumerate(text):
                if 0 <= cy < map_rows and 0 <= cx + i < cols:
                    over[(cy, cx + i)] = (ch, C_LABEL, True)

        out = ["\x1b[H"]
        for r in range(map_rows):
            line, last = [], None
            for c in range(cols):
                o = over.get((r, c))
                if o:
                    ch, col, bold = o
                    style = (col, bold)
                elif bits[r][c]:
                    ch, style = chr(0x2800 + bits[r][c]), (colour[r][c], False)
                else:
                    ch, style = " ", None
                if style != last:
                    line.append("\x1b[0m" if style is None else ("\x1b[0;1m" if style[1] else "\x1b[0m") + _fg(style[0]))
                    last = style
                line.append(ch)
            out.append("".join(line) + "\x1b[0m\x1b[K\n")

        first = sum(1 for b in buses if b[2] == "FSYO")
        legend = f" {_fg(C_FIRST)}\x1b[1m↑\x1b[0m First {first}   {_fg(C_STAGE)}\x1b[1m↑\x1b[0m Stagecoach {len(buses) - first}"
        bar = f"\x1b[48;5;{C_BAR}m {status} \x1b[K\x1b[0m"
        out.append(bar + "\n")
        out.append(legend + (f"   \x1b[33m{note}\x1b[0m" if note else "") + "\x1b[K")
        sys.stdout.write("".join(out))
        sys.stdout.flush()
