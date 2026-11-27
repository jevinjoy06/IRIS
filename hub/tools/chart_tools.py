"""``chart_make`` (W2-c): a bar / line / scatter / histogram / pie chart as a NEW PNG or SVG in the artifacts folder.

Design (each point has adversarial tests in ``tests/test_tools_chart.py``):

* matplotlib is NOT in ``hub/requirements.lock.txt``, so there is no heavy library and no child process: charts are
  drawn by a small self-contained stdlib renderer (``Scene`` primitives -> PNG via zlib, or SVG text). Everything is
  bounded instead of sandboxed: fixed figure sizes (at most 1200x750 pixels), at most ``MAX_POINTS`` points, 6 series,
  100 bars, 12 pie slices, a wall-clock timeout, and no model-controlled text is ever interpolated into a script or
  source (there is none): text only ever reaches the bitmap font or an XML-escaped ``<text>`` node.
* Input is either a table file (read with the SAFE ``data_tools`` loader: file sandbox, size/zip/time budgets, nothing
  evaluated) or small inline arrays. NaN, infinity, booleans, strings and numbers beyond 1e15 are dropped and counted,
  never drawn.
* Title, axis labels, categories and series names are TEXT: control / bidi / zero-width characters removed, length
  capped, XML-escaped in SVG. The SVG has a fixed element set (no script, style, foreignObject, image or links).
* The output goes through ``hub.artifacts.write_artifact`` only (new unique file, quotas). The tool has no path
  argument, so it cannot write anywhere else.
"""
from __future__ import annotations

import asyncio
import math
import re
import struct
import unicodedata
import zlib
from dataclasses import dataclass, field
from xml.sax.saxutils import escape as _xml_escape

from hub import artifacts
from hub.tools import chart_font, data_tools as dt, policy_decl

CHART_TYPES = ("bar", "line", "scatter", "histogram", "pie")
SIZES = {"small": (480, 320), "medium": (800, 500), "large": (1200, 750)}
FORMATS = ("png", "svg")
MAX_POINTS = 2000          # per series
MAX_SERIES = 6
MAX_BARS = 100             # categories drawn in a bar chart
MAX_SLICES = 12
MAX_BINS = 50
MAX_TEXT = 120
MAX_LABEL = 40             # category / series name
MAX_ABS = 1e15
MAX_PIXELS = 1_000_000
MAX_STEPS = 3_000_000      # line-drawing steps per image
TOOL_TIMEOUT_S = 45.0
PALETTE = ((0, 114, 178), (230, 159, 0), (0, 158, 115), (213, 94, 0), (204, 121, 167), (86, 180, 233), (240, 228, 66),
           (110, 110, 110))
BLACK = (30, 30, 30)
GRID = (222, 222, 222)
AXIS = (90, 90, 90)
WHITE = (255, 255, 255)


class ChartError(Exception):
    """Expected failure; the message is shown to the model as-is."""


# ---- text hygiene ---------------------------------------------------------------------------------------------------
_BAD_CHARS = re.compile("[\x00-\x1f\x7f-\x9f​-‏ -‮⁠-⁯﻿￹-￿\ud800-\udfff]")


def clean_text(v: object, limit: int = MAX_TEXT) -> str:
    """Plain display text: no control, bidi, zero-width or non-character code points; collapsed whitespace; capped."""
    if v is None or isinstance(v, bool):
        return ""
    s = v if isinstance(v, str) else (fmt_num(v) if isinstance(v, (int, float)) else str(v))
    s = unicodedata.normalize("NFC", s[:limit * 4])
    s = re.sub(r"\s+", " ", _BAD_CHARS.sub(" ", s)).strip()
    return s[:limit]


def fmt_num(v: float) -> str:
    v = float(v) + 0.0
    if v == 0:
        return "0"
    return "%.4g" % v


# ---- scene (backend independent) ------------------------------------------------------------------------------------
@dataclass
class Scene:
    w: int
    h: int
    items: list = field(default_factory=list)
    title_text: str = ""

    def rect(self, x, y, w, h, color):
        self.items.append(("rect", x, y, w, h, color))

    def line(self, x1, y1, x2, y2, color, t=1):
        self.items.append(("line", x1, y1, x2, y2, color, t))

    def circle(self, cx, cy, r, color):
        self.items.append(("circle", cx, cy, r, color))

    def wedge(self, cx, cy, r, a0, a1, color):
        self.items.append(("wedge", cx, cy, r, a0, a1, color))

    def text(self, x, y, s, color=BLACK, scale=1, anchor="start", rot=False):
        if s:
            self.items.append(("text", x, y, s, color, scale, anchor, rot))


def text_w(s: str, scale: int = 1) -> int:
    return max(0, len(s) * chart_font.ADVANCE * scale - scale)


def fit(s: str, max_w: float, scale: int = 1) -> str:
    if text_w(s, scale) <= max_w:
        return s
    n = int(max_w // (chart_font.ADVANCE * scale)) - 1
    return (s[:n].rstrip() + "..") if n > 1 else s[:max(0, n + 1)]


# ---- PNG backend ----------------------------------------------------------------------------------------------------
class _Raster:
    def __init__(self, w: int, h: int) -> None:
        self.w, self.h = w, h
        self.buf = bytearray(b"\xff" * (w * h * 3))
        self.steps = 0

    def rect(self, x, y, w, h, c) -> None:
        x0, y0 = max(0, int(round(x))), max(0, int(round(y)))
        x1, y1 = min(self.w, int(round(x + w))), min(self.h, int(round(y + h)))
        if x1 <= x0 or y1 <= y0:
            return
        row = bytes(c) * (x1 - x0)
        for yy in range(y0, y1):
            o = (yy * self.w + x0) * 3
            self.buf[o:o + len(row)] = row

    def px(self, x: int, y: int, c) -> None:
        if 0 <= x < self.w and 0 <= y < self.h:
            o = (y * self.w + x) * 3
            self.buf[o:o + 3] = bytes(c)

    def line(self, x1, y1, x2, y2, c, t) -> None:
        x1, y1, x2, y2 = int(round(x1)), int(round(y1)), int(round(x2)), int(round(y2))
        if y1 == y2:
            self.rect(min(x1, x2), y1 - t // 2, abs(x2 - x1) + 1, t, c)
            return
        if x1 == x2:
            self.rect(x1 - t // 2, min(y1, y2), t, abs(y2 - y1) + 1, c)
            return
        dx, dy = abs(x2 - x1), -abs(y2 - y1)
        sx, sy = (1 if x1 < x2 else -1), (1 if y1 < y2 else -1)
        err = dx + dy
        x, y = x1, y1
        n = dx - dy + 2
        self.steps += n
        if self.steps > MAX_STEPS:
            raise ChartError("the chart is too complex to draw")
        off = t // 2
        for _ in range(n):
            self.rect(x - off, y - off, t, t, c)
            if x == x2 and y == y2:
                break
            e2 = 2 * err
            if e2 >= dy:
                err += dy
                x += sx
            if e2 <= dx:
                err += dx
                y += sy

    def circle(self, cx, cy, r, c) -> None:
        cx, cy, r = int(round(cx)), int(round(cy)), int(round(r))
        for dy in range(-r, r + 1):
            half = math.isqrt(r * r - dy * dy)
            self.rect(cx - half, cy + dy, 2 * half + 1, 1, c)

    def wedge(self, cx, cy, r, a0, a1, c) -> None:
        cx, cy, r = int(round(cx)), int(round(cy)), int(round(r))
        two_pi = 2 * math.pi
        for dy in range(-r, r + 1):
            half = math.isqrt(r * r - dy * dy)
            for dx in range(-half, half + 1):
                a = math.atan2(dx, -dy) % two_pi
                if a0 <= a < a1 or (a1 >= two_pi - 1e-9 and a >= a0):
                    self.px(cx + dx, cy + dy, c)

    def text(self, x, y, s, c, scale, anchor, rot) -> None:
        L = text_w(s, scale)
        hh = chart_font.GLYPH_H * scale
        if rot:
            ox, oy = int(round(x)) - hh // 2, int(round(y)) + L // 2     # unrotated top-left maps to bottom-left
        else:
            ox = int(round(x)) - (L // 2 if anchor == "middle" else L if anchor == "end" else 0)
            oy = int(round(y))
        for i, ch in enumerate(s.upper()):
            g = chart_font.glyph(ch)
            gx = i * chart_font.ADVANCE * scale
            for r, row in enumerate(g):
                for k, bit in enumerate(row):
                    if bit != "#":
                        continue
                    u, v = gx + k * scale, r * scale
                    if rot:
                        self.rect(ox + v, oy - u - scale, scale, scale, c)
                    else:
                        self.rect(ox + u, oy + v, scale, scale, c)

    def png(self) -> bytes:
        stride = self.w * 3
        raw = b"".join(b"\x00" + bytes(self.buf[r * stride:(r + 1) * stride]) for r in range(self.h))

        def chunk(tag: bytes, body: bytes) -> bytes:
            return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)

        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", self.w, self.h, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def render_png(scene: Scene) -> bytes:
    r = _Raster(scene.w, scene.h)
    for it in scene.items:
        k = it[0]
        if k == "rect":
            r.rect(*it[1:])
        elif k == "line":
            r.line(*it[1:])
        elif k == "circle":
            r.circle(*it[1:])
        elif k == "wedge":
            r.wedge(*it[1:])
        elif k == "text":
            r.text(*it[1:])
    return r.png()


def decode_png_pixels(png: bytes) -> tuple[int, int, bytes]:
    """Test/verification helper: (width, height, raw RGB rows without filter bytes) of a PNG this module wrote."""
    if not png.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("not a PNG")
    pos, idat, w, h = 8, b"", 0, 0
    while pos < len(png):
        n = struct.unpack(">I", png[pos:pos + 4])[0]
        tag, body = png[pos + 4:pos + 8], png[pos + 8:pos + 8 + n]
        if tag == b"IHDR":
            w, h = struct.unpack(">II", body[:8])
        elif tag == b"IDAT":
            idat += body
        pos += 12 + n
    raw = zlib.decompress(idat)
    stride = w * 3 + 1
    return w, h, b"".join(raw[i * stride + 1:(i + 1) * stride] for i in range(h))


# ---- SVG backend ----------------------------------------------------------------------------------------------------
def _hex(c) -> str:
    return "#%02x%02x%02x" % tuple(c)


def _fn(v) -> str:
    s = "%.2f" % float(v)
    return s.rstrip("0").rstrip(".") if "." in s else s


def render_svg(scene: Scene) -> bytes:
    """Fixed element set: svg, title, rect, line, circle, path, text. All numbers are formatted by us, all colors come
    from the palette, all text is XML-escaped; nothing from the caller is ever an attribute name or value."""
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{scene.w}" height="{scene.h}" '
           f'viewBox="0 0 {scene.w} {scene.h}" role="img">']
    if scene.title_text:
        out.append(f"<title>{_xml_escape(scene.title_text)}</title>")
    out.append(f'<rect x="0" y="0" width="{scene.w}" height="{scene.h}" fill="#ffffff"/>')
    for it in scene.items:
        k = it[0]
        if k == "rect":
            _, x, y, w, h, c = it
            out.append(f'<rect x="{_fn(x)}" y="{_fn(y)}" width="{_fn(w)}" height="{_fn(h)}" fill="{_hex(c)}"/>')
        elif k == "line":
            _, x1, y1, x2, y2, c, t = it
            out.append(f'<line x1="{_fn(x1)}" y1="{_fn(y1)}" x2="{_fn(x2)}" y2="{_fn(y2)}" stroke="{_hex(c)}" '
                       f'stroke-width="{_fn(t)}"/>')
        elif k == "circle":
            _, cx, cy, r, c = it
            out.append(f'<circle cx="{_fn(cx)}" cy="{_fn(cy)}" r="{_fn(r)}" fill="{_hex(c)}"/>')
        elif k == "wedge":
            _, cx, cy, r, a0, a1, c = it
            if a1 - a0 >= 2 * math.pi - 1e-9:
                out.append(f'<circle cx="{_fn(cx)}" cy="{_fn(cy)}" r="{_fn(r)}" fill="{_hex(c)}"/>')
            else:
                p0 = (cx + r * math.sin(a0), cy - r * math.cos(a0))
                p1 = (cx + r * math.sin(a1), cy - r * math.cos(a1))
                big = 1 if a1 - a0 > math.pi else 0
                out.append(f'<path d="M {_fn(cx)} {_fn(cy)} L {_fn(p0[0])} {_fn(p0[1])} A {_fn(r)} {_fn(r)} 0 {big} 1 '
                           f'{_fn(p1[0])} {_fn(p1[1])} Z" fill="{_hex(c)}"/>')
        elif k == "text":
            _, x, y, s, c, scale, anchor, rot = it
            size = 8 * scale
            if rot:
                out.append(f'<text transform="rotate(-90 {_fn(x)} {_fn(y)})" x="{_fn(x)}" y="{_fn(y + 3.5 * scale)}" '
                           f'font-size="{size}" font-family="sans-serif" fill="{_hex(c)}" text-anchor="middle">'
                           f"{_xml_escape(s)}</text>")
            else:
                out.append(f'<text x="{_fn(x)}" y="{_fn(y + 7 * scale)}" font-size="{size}" font-family="sans-serif" '
                           f'fill="{_hex(c)}" text-anchor="{anchor}">{_xml_escape(s)}</text>')
    out.append("</svg>")
    return "\n".join(out).encode("utf-8")


# ---- data -----------------------------------------------------------------------------------------------------------
@dataclass
class Data:
    categories: list[str] | None = None            # x labels (bar/line/pie)
    x: list[float | None] | None = None             # numeric x (line/scatter)
    series: list[tuple[str, list[float | None]]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    skipped: int = 0
    complete: bool = True
    from_file: object = None


def _val(v) -> float | None:
    f = dt._num(v)
    if f is None or abs(f) > MAX_ABS:
        return None
    return f


def _list(v, what: str, cap: int = MAX_POINTS) -> list:
    if v is None:
        return []
    if not isinstance(v, list):
        raise ChartError(f"{what} must be a list")
    if len(v) > cap:
        raise ChartError(f"{what} has too many entries (max {cap})")
    return v


def _from_inline(a: dict) -> Data:
    d = Data()
    cats = _list(a.get("categories"), "categories")
    xs = _list(a.get("x_values"), "x_values")
    if cats:
        d.categories = [clean_text(c, MAX_LABEL) for c in cats]
    if xs:
        d.x = [_val(v) for v in xs]
    raw_series = a.get("series")
    if raw_series is None and a.get("values") is not None:
        raw_series = [{"name": a.get("series_name") or "values", "values": a.get("values")}]
    if not isinstance(raw_series, list) or not raw_series:
        raise ChartError("give `series` (a list of {name, values}) or `values`, or a table `path` with `y_columns`")
    if len(raw_series) > MAX_SERIES:
        raise ChartError(f"too many series (max {MAX_SERIES})")
    for i, s in enumerate(raw_series):
        if not isinstance(s, dict):
            raise ChartError("each series must be an object {name, values}")
        vals = _list(s.get("values"), f"series {i + 1} values")
        if not vals:
            raise ChartError(f"series {i + 1} has no values")
        d.series.append((clean_text(s.get("name"), MAX_LABEL) or f"series {i + 1}", [_val(v) for v in vals]))
    return d


def _column(t, ref, what: str) -> int:
    cols = t.columns
    if isinstance(ref, bool) or not isinstance(ref, (str, int)):
        raise ChartError(f"{what} must be a column name or number")
    if isinstance(ref, int):
        if 1 <= ref <= len(cols):
            return ref - 1
        raise ChartError(f"{what}: column number {ref} is out of range (1..{len(cols)})")
    for i, c in enumerate(cols):
        if c == ref:
            return i
    low = [c.lower() for c in cols]
    if ref.lower() in low:
        return low.index(ref.lower())
    raise ChartError(f"{what}: no column named {clean_text(ref, 40)!r}; columns: "
                     + ", ".join(clean_text(c, 30) for c in cols[:30]))


def _from_table(a: dict) -> Data:
    path = a.get("path")
    p = dt._resolve(path, tuple(dt.TABLE_EXTS) + dt.XLSX_EXTS)
    t = dt.load_table(p, sheet=a.get("sheet"), header=True, delimiter=a.get("delimiter"), clock=dt._Clock())
    d = Data(from_file=p, complete=t.complete)
    d.notes.extend(n for n in t.notes if not n.startswith("encoding"))
    ycols = a.get("y_columns")
    if isinstance(ycols, (str, int)) and not isinstance(ycols, bool):
        ycols = [ycols]
    if not isinstance(ycols, list) or not ycols:
        raise ChartError("y_columns is required with a table path (a column name or a list of names)")
    if len(ycols) > MAX_SERIES:
        raise ChartError(f"too many y_columns (max {MAX_SERIES})")
    rows = t.rows
    if len(rows) > MAX_POINTS:
        rows = rows[:MAX_POINTS]
        d.complete = False
        d.notes.append(f"only the first {MAX_POINTS} rows are charted")
    if not rows:
        raise ChartError("the table has no data rows")
    xi = a.get("x_column")
    if xi is not None:
        i = _column(t, xi, "x_column")
        raw = [r[i] if i < len(r) else None for r in rows]
        nums = [_val(v) for v in raw]
        if all(v is not None for v in nums):
            d.x = nums
        d.categories = [clean_text(v, MAX_LABEL) for v in raw]
    for y in ycols:
        i = _column(t, y, "y_columns")
        d.series.append((clean_text(t.columns[i], MAX_LABEL) or f"col{i + 1}",
                         [_val(r[i] if i < len(r) else None) for r in rows]))
    return d


# ---- axes -----------------------------------------------------------------------------------------------------------
def nice_ticks(lo: float, hi: float, n: int = 5) -> list[float]:
    if not (math.isfinite(lo) and math.isfinite(hi)):
        raise ChartError("the data range is not finite")
    if hi < lo:
        lo, hi = hi, lo
    if hi == lo:
        pad = abs(lo) * 0.5 or 1.0
        lo, hi = lo - pad, hi + pad
    raw = (hi - lo) / n
    mag = 10 ** math.floor(math.log10(raw))
    step = next((m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw), 10 * mag)
    start = math.floor(lo / step + 1e-9) * step
    ticks, i = [], 0
    while True:
        v = round(start + i * step, 12)
        ticks.append(v)
        if v >= hi - step * 1e-9 or i > 20:
            break
        i += 1
    return ticks


@dataclass
class Frame:
    scene: Scene
    x0: float
    y0: float
    x1: float
    y1: float

    @property
    def w(self): return self.x1 - self.x0

    @property
    def h(self): return self.y1 - self.y0


def _new_scene(size: str, title: str, legend: list[tuple[str, tuple]] | None) -> tuple[Scene, Frame]:
    w, h = SIZES[size]
    if w * h > MAX_PIXELS:
        raise ChartError("figure too large")
    sc = Scene(w, h, title_text=title)
    big = 2 if w >= 800 else 1
    if title:
        sc.text(w / 2, 10, fit(title, w - 20, big), BLACK, big, "middle")
    top = 36 + (18 if big == 2 else 12) if legend else 36
    if legend:
        x = 12.0
        for name, col in legend:
            label = fit(name, 140)
            need = 14 + text_w(label) + 14
            if x + need > w - 8:
                break
            sc.rect(x, top - 16, 8, 8, col)
            sc.text(x + 12, top - 16, label, BLACK)
            x += need
    return sc, Frame(sc, 64, top, w - 16, h - (56 if big == 2 else 50))


def _y_axis(f: Frame, ticks: list[float], ylabel: str) -> tuple[float, float]:
    lo, hi = ticks[0], ticks[-1]
    for v in ticks:
        y = f.y1 - (v - lo) / (hi - lo) * f.h
        f.scene.line(f.x0, y, f.x1, y, GRID, 1)
        f.scene.text(f.x0 - 6, y - 3, fmt_num(v), AXIS, 1, "end")
    f.scene.line(f.x0, f.y0, f.x0, f.y1, AXIS, 1)
    f.scene.line(f.x0, f.y1, f.x1, f.y1, AXIS, 1)
    if ylabel:
        f.scene.text(10, (f.y0 + f.y1) / 2, fit(ylabel, f.h), BLACK, 1, "middle", rot=True)
    return lo, hi


def _x_label(f: Frame, xlabel: str) -> None:
    if xlabel:
        f.scene.text((f.x0 + f.x1) / 2, f.scene.h - 14, fit(xlabel, f.w), BLACK, 1, "middle")


def _x_numeric_axis(f: Frame, lo: float, hi: float) -> list[float]:
    ticks = nice_ticks(lo, hi)
    for v in ticks:
        x = f.x0 + (v - ticks[0]) / (ticks[-1] - ticks[0]) * f.w
        f.scene.line(x, f.y1, x, f.y1 + 4, AXIS, 1)
        f.scene.text(x, f.y1 + 7, fmt_num(v), AXIS, 1, "middle")
    return ticks


def _x_category_labels(f: Frame, labels: list[str], positions: list[float], band: float) -> None:
    every = max(1, math.ceil(46 / max(band, 1)))
    for i, (lab, x) in enumerate(zip(labels, positions)):
        if i % every == 0:
            f.scene.text(x, f.y1 + 7, fit(lab, max(band * every - 2, 24)), AXIS, 1, "middle")


# ---- chart painters -------------------------------------------------------------------------------------------------
def _y_range(vals: list[float], zero: bool) -> tuple[float, float]:
    lo, hi = min(vals), max(vals)
    if zero:
        lo, hi = min(lo, 0.0), max(hi, 0.0)
    return lo, hi


def _labels(d: Data, n: int) -> list[str]:
    if d.categories:
        labs = list(d.categories[:n])
        return labs + [str(i + 1) for i in range(len(labs), n)]
    return [str(i + 1) for i in range(n)]


def _paint_bar(d: Data, size, title, xl, yl) -> Scene:
    n = max(len(v) for _, v in d.series)
    shown = min(n, MAX_BARS)
    if n > MAX_BARS:
        d.notes.append(f"only the first {MAX_BARS} categories are drawn")
        d.complete = False
    vals = [v for _, s in d.series for v in s[:shown] if v is not None]
    if not vals:
        raise ChartError("no plottable numbers (NaN, infinity, text and huge values are ignored)")
    k = len(d.series)
    legend = [(nm, PALETTE[i % len(PALETTE)]) for i, (nm, _) in enumerate(d.series)] if k > 1 else None
    sc, f = _new_scene(size, title, legend)
    ticks = nice_ticks(*_y_range(vals, True))
    lo, hi = _y_axis(f, ticks, yl)
    band = f.w / shown
    group = band * 0.8
    bw = max(group / k, 1.0)
    zero_y = f.y1 - (0 - lo) / (hi - lo) * f.h
    for si, (_, s) in enumerate(d.series):
        col = PALETTE[si % len(PALETTE)]
        for i in range(min(shown, len(s))):
            v = s[i]
            if v is None:
                continue
            x = f.x0 + i * band + (band - group) / 2 + si * bw
            y = f.y1 - (v - lo) / (hi - lo) * f.h
            sc.rect(x, min(y, zero_y), max(bw - (1 if bw > 3 else 0), 1), max(abs(zero_y - y), 1), col)
    sc.line(f.x0, zero_y, f.x1, zero_y, BLACK, 1)
    _x_category_labels(f, _labels(d, shown), [f.x0 + (i + 0.5) * band for i in range(shown)], band)
    _x_label(f, xl)
    return sc


def _xy_points(d: Data, need_numeric: bool) -> tuple[list[float | None] | None, int]:
    n = max(len(v) for _, v in d.series)
    if d.x is not None:
        if len(d.x) < n:
            raise ChartError(f"x has {len(d.x)} values but a series has {n}")
        return d.x[:n], n
    if need_numeric:
        raise ChartError("scatter needs numeric x: give x_column (numbers only) or x_values")
    return None, n


def _paint_xy(d: Data, size, title, xl, yl, scatter: bool) -> Scene:
    xs, n = _xy_points(d, scatter)
    vals = [v for _, s in d.series for v in s if v is not None]
    if not vals:
        raise ChartError("no plottable numbers (NaN, infinity, text and huge values are ignored)")
    k = len(d.series)
    legend = [(nm, PALETTE[i % len(PALETTE)]) for i, (nm, _) in enumerate(d.series)] if k > 1 else None
    sc, f = _new_scene(size, title, legend)
    ticks = nice_ticks(*_y_range(vals, False))
    lo, hi = _y_axis(f, ticks, yl)
    r = 3 if sc.w >= 800 else 2
    if xs is not None:
        good = [x for x in xs if x is not None]
        if not good:
            raise ChartError("x has no plottable numbers")
        xt = _x_numeric_axis(f, min(good), max(good))
        px = lambda i: f.x0 + (xs[i] - xt[0]) / (xt[-1] - xt[0]) * f.w  # noqa: E731
        ok = lambda i: xs[i] is not None  # noqa: E731
    else:
        band = f.w / max(n - 1, 1) if n > 1 else 0
        positions = [f.x0 + (i * band if n > 1 else f.w / 2) for i in range(n)]
        _x_category_labels(f, _labels(d, n), positions, band if n > 1 else f.w)
        px = lambda i: positions[i]  # noqa: E731
        ok = lambda i: True  # noqa: E731
    for si, (_, s) in enumerate(d.series):
        col = PALETTE[si % len(PALETTE)]
        prev = None
        for i in range(min(n, len(s))):
            v = s[i]
            if v is None or not ok(i):
                prev = None
                continue
            x, y = px(i), f.y1 - (v - lo) / (hi - lo) * f.h
            if scatter:
                sc.circle(x, y, r, col)
            else:
                if prev is not None:
                    sc.line(prev[0], prev[1], x, y, col, 2)
                prev = (x, y)
        if not scatter and n <= 100:
            for i in range(min(n, len(s))):
                if s[i] is not None and ok(i):
                    sc.circle(px(i), f.y1 - (s[i] - lo) / (hi - lo) * f.h, 2, col)
    _x_label(f, xl)
    return sc


def histogram_bins(values: list[float], bins: int) -> tuple[list[int], float, float]:
    lo, hi = min(values), max(values)
    if lo == hi:
        lo, hi = lo - 0.5, hi + 0.5
    counts = [0] * bins
    for v in values:
        counts[min(bins - 1, int((v - lo) / (hi - lo) * bins))] += 1
    return counts, lo, hi


def _paint_hist(d: Data, size, title, xl, yl, bins: int) -> Scene:
    values = [v for v in d.series[0][1] if v is not None]
    if not values:
        raise ChartError("no plottable numbers (NaN, infinity, text and huge values are ignored)")
    counts, lo, hi = histogram_bins(values, bins)
    sc, f = _new_scene(size, title, None)
    ticks = nice_ticks(0, float(max(counts)))
    _y_axis(f, ticks, yl or "count")
    bw = f.w / bins
    top = ticks[-1]
    for i, c in enumerate(counts):
        if c:
            h = c / top * f.h
            sc.rect(f.x0 + i * bw, f.y1 - h, max(bw - 1, 1), h, PALETTE[0])
    xt = nice_ticks(lo, hi) if lo != hi else [lo, hi]
    for v in xt:
        x = f.x0 + (v - lo) / (hi - lo) * f.w
        if f.x0 - 1 <= x <= f.x1 + 1:
            sc.line(x, f.y1, x, f.y1 + 4, AXIS, 1)
            sc.text(x, f.y1 + 7, fmt_num(v), AXIS, 1, "middle")
    _x_label(f, xl)
    return sc


def _paint_pie(d: Data, size, title) -> Scene:
    vals = d.series[0][1]
    if len(vals) > MAX_SLICES:
        raise ChartError(f"a pie chart can have at most {MAX_SLICES} slices (got {len(vals)}); use a bar chart")
    nums = [0.0 if v is None else v for v in vals]
    if any(v < 0 for v in nums):
        raise ChartError("pie values must not be negative")
    total = sum(nums)
    if not total > 0 or not math.isfinite(total):
        raise ChartError("pie values must add up to more than zero")
    labels = _labels(d, len(nums))
    sc, f = _new_scene(size, title, None)
    cx, cy = f.x0 + f.w * 0.32, (f.y0 + f.y1) / 2
    r = max(10, int(min(f.w * 0.3, f.h / 2) - 4))
    a = 0.0
    nonzero = [i for i, v in enumerate(nums) if v > 0]
    for i in nonzero:
        a1 = 2 * math.pi if i == nonzero[-1] else a + nums[i] / total * 2 * math.pi
        sc.wedge(cx, cy, r, a, a1, PALETTE[i % len(PALETTE)])
        a = a1
    lx, ly = f.x0 + f.w * 0.68, max(f.y0, cy - len(nums) * 7)
    for i, v in enumerate(nums):
        sc.rect(lx, ly + i * 14, 8, 8, PALETTE[i % len(PALETTE)])
        sc.text(lx + 12, ly + i * 14, fit(f"{labels[i]} {v / total * 100:.1f}%", f.x1 - lx - 12), BLACK)
    return sc


# ---- the tool -------------------------------------------------------------------------------------------------------
def _bounded_int(v, lo, hi, default, what):
    if v is None:
        return default
    if isinstance(v, bool) or not isinstance(v, int):
        raise ChartError(f"{what} must be an integer")
    if not lo <= v <= hi:
        raise ChartError(f"{what} must be between {lo} and {hi}")
    return v


def chart_make(a: dict) -> dict:
    ctype = a.get("chart_type")
    if ctype not in CHART_TYPES:
        raise ChartError(f"chart_type must be one of: {', '.join(CHART_TYPES)}")
    size = a.get("size", "medium")
    if size not in SIZES:
        raise ChartError(f"size must be one of: {', '.join(SIZES)}")
    fmt = a.get("format", "png")
    if fmt not in FORMATS:
        raise ChartError(f"format must be one of: {', '.join(FORMATS)}")
    for key in ("title", "x_label", "y_label", "name"):
        v = a.get(key)
        if v is not None and not isinstance(v, str):
            raise ChartError(f"{key} must be text")
    title, xl, yl = clean_text(a.get("title")), clean_text(a.get("x_label")), clean_text(a.get("y_label"))
    bins = _bounded_int(a.get("bins"), 1, MAX_BINS, 10, "bins")
    d = _from_table(a) if a.get("path") is not None else _from_inline(a)
    total = sum(len(v) for _, v in d.series)
    d.skipped = sum(1 for _, s in d.series for v in s if v is None)
    if ctype == "bar":
        sc = _paint_bar(d, size, title, xl, yl)
    elif ctype in ("line", "scatter"):
        sc = _paint_xy(d, size, title, xl, yl, ctype == "scatter")
    elif ctype == "histogram":
        sc = _paint_hist(d, size, title, xl, yl, bins)
    else:
        sc = _paint_pie(d, size, title)
    data = render_png(sc) if fmt == "png" else render_svg(sc)
    try:
        ref = artifacts.write_artifact(fmt, a.get("name") or title or ctype, data)
        path = str(artifacts.artifact_path(ref))
    except artifacts.ArtifactError as e:
        raise ChartError(str(e)) from e
    notes = list(d.notes)
    if d.skipped:
        notes.append(f"{d.skipped} of {total} values were not plottable numbers (blank, text, NaN, infinity or over 1e15) and were left out")
    summary = (f"{ctype} chart, {len(d.series)} series, {total - d.skipped} points, {sc.w}x{sc.h} {fmt.upper()}"
               + (f", titled {title!r}" if title else "") + f". Saved as artifact {ref.ref}."
               + ("".join(" Note: " + n + "." for n in notes)))
    out = {"ok": True, "artifact": ref.as_dict(), "path": path, "summary": summary,
           "chart": {"type": ctype, "format": fmt, "width": sc.w, "height": sc.h, "series": [n for n, _ in d.series],
                     "points": total - d.skipped, "skipped": d.skipped, "complete": d.complete}}
    if d.from_file is not None:
        out = dt._mark(d.from_file, out)
    return out


# ---- registration ---------------------------------------------------------------------------------------------------
TOOL_DEFINITIONS = [
    {"type": "function", "function": {
        "name": "chart_make",
        "description": "Draw a bar, line, scatter, histogram or pie chart as a NEW PNG (default) or SVG image saved in "
                       "IRIS's artifacts folder; returns the artifact reference and path. Data comes from a CSV/TSV/XLSX "
                       "table (path + y_columns, optional x_column) or small inline arrays (series, optional categories "
                       "or x_values). Titles and labels are plain text. Limits: 2000 points per series, 6 series, 100 "
                       "bars, 12 pie slices; NaN, infinity and text values are left out and counted. Never overwrites a file.",
        "parameters": {"type": "object", "properties": {
            "chart_type": {"type": "string", "enum": list(CHART_TYPES)},
            "path": {"type": "string", "description": "Table file path (CSV/TSV/XLSX) inside the file sandbox."},
            "sheet": {"type": "string", "description": "Sheet name or number for XLSX."},
            "x_column": {"type": "string", "description": "Column for x values / category labels (name or 1-based number)."},
            "y_columns": {"type": "array", "items": {"type": "string"},
                          "description": "Column(s) to plot, up to 6 (histogram and pie use the first)."},
            "series": {"type": "array", "description": "Inline data: up to 6 objects {name, values:[numbers]}.",
                       "items": {"type": "object", "properties": {"name": {"type": "string"},
                                                                  "values": {"type": "array", "items": {"type": "number"}}}}},
            "values": {"type": "array", "items": {"type": "number"}, "description": "Inline single series shortcut."},
            "categories": {"type": "array", "items": {"type": "string"}, "description": "Inline category labels."},
            "x_values": {"type": "array", "items": {"type": "number"}, "description": "Inline numeric x values."},
            "title": {"type": "string"}, "x_label": {"type": "string"}, "y_label": {"type": "string"},
            "bins": {"type": "integer", "description": "Histogram bins (1-50, default 10)."},
            "size": {"type": "string", "enum": list(SIZES), "description": "Figure size (default medium 800x500)."},
            "format": {"type": "string", "enum": list(FORMATS)},
            "name": {"type": "string", "description": "Cosmetic file-name prefix (sanitised)."}},
            "required": ["chart_type"]}}},
]
CHART_TOOL_NAMES = frozenset(d["function"]["name"] for d in TOOL_DEFINITIONS)

for _n in sorted(CHART_TOOL_NAMES):
    policy_decl.declare(_n, policy_decl.ToolPolicy(
        policy="gated", egress="local", domain="files_scratch",
        runs_on="hub machine (stdlib renderer; writes one new file in the artifacts folder)", result_taint="file"))


def _run_sync(name: str, a: dict) -> dict:
    if name != "chart_make":
        return {"ok": False, "error": f"unknown chart tool {name}"}
    try:
        return chart_make(a)
    except (ChartError, dt.DataError) as e:
        return {"ok": False, "error": str(e)}
    except (MemoryError, RecursionError, OverflowError):
        return {"ok": False, "error": "the data is too large or extreme to chart"}
    except (OSError, ValueError, KeyError, IndexError, TypeError, ZeroDivisionError) as e:
        return {"ok": False, "error": f"could not draw the chart ({type(e).__name__})"}


async def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    a = args if isinstance(args, dict) else {}
    try:
        return await asyncio.wait_for(asyncio.to_thread(_run_sync, name, a), TOOL_TIMEOUT_S)
    except asyncio.TimeoutError:
        return {"ok": False, "error": "drawing the chart took too long and was abandoned"}
