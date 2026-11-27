"""Streaming VCD (value change dump) reader for ``vcd_read`` / ``vcd_plot`` (W6-02).

stdlib only, no ``hub`` import (it also runs as the body of a child interpreter, like ``doc_worker``).

Design:

* STREAMING: the file is read line by line and never held in memory. Only the signals the request selected keep state
  (last value, at most ``MAX_CHANGES`` changes inside the window, a few counters). Parsing stops as soon as the
  simulation time passes ``t_end``.
* CAPS: bytes (``MAX_BYTES`` checked before the first read), header lines, signal definitions, selected signals
  (``MAX_SELECT``), changes returned per signal (10 000), a wall-clock budget, and an absolute line budget. Anything
  cut is reported (``truncated``) and never silent.
* ISOLATION: the whole parse runs in a child interpreter (``run_isolated``) that puts itself in a Job Object / rlimit
  (``hub.sandbox.job``) before it opens the file and is killed at a wall-clock deadline. If the limits cannot be set,
  the file is not read (fail closed).
* The file is untrusted: names are cleaned by the caller (``hub.text_safety``), values are never evaluated.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = str(Path(__file__).resolve().parents[2])
MAX_BYTES = 25 * 1024 * 1024
MAX_CHANGES = 10_000            # changes returned per signal
MAX_SIGNALS = 20_000            # definitions kept
MAX_SELECT = 32
MAX_HEADER_LINES = 200_000
MAX_LINES = 60_000_000
TIME_BUDGET_S = 20.0
WALL_S = 30.0
CHILD_MEMORY_MB = 1024
CHILD_CPU_S = 40
MAX_OUT = 8 * 1024 * 1024
MAX_NAME = 200
_SLOTS = threading.BoundedSemaphore(2)
_ENV_ALLOW = ("PATH", "SYSTEMROOT", "TEMP", "TMP")
_BOOT = "import sys; sys.path.insert(0, sys.argv[1]); from hub.tools import vcd; vcd.main(sys.argv[2], sys.argv[3])"

ACTIONS = ("signals", "value_at", "changes", "edges", "assert")
_UNITS = {"s": 1.0, "ms": 1e-3, "us": 1e-6, "ns": 1e-9, "ps": 1e-12, "fs": 1e-15}
_SCALARS = frozenset("01xXzZuUwWlLhH-")
_SKIP_CMDS = frozenset({"$dumpvars", "$dumpall", "$dumpon", "$dumpoff", "$end"})
_SCALAR_FIX = {"u": "x", "w": "x", "-": "x", "l": "0", "h": "1"}
_INT_TICKS = re.compile(r"^\d{1,18}$")
_TIME_UNIT = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(s|ms|us|ns|ps|fs)\s*$", re.I)
_TS = re.compile(r"^\s*(1|10|100)\s*(s|ms|us|ns|ps|fs)\s*$", re.I)


class VcdError(Exception):
    """Expected failure; the message is safe to show."""


def _clean_name(s: str) -> str:
    return "".join(c for c in s if c.isprintable())[:MAX_NAME]


# ---- values ---------------------------------------------------------------------------------------------------------
def norm_scalar(v: str) -> str:
    v = v.lower()
    return _SCALAR_FIX.get(v, v)


def norm_vector(bits: str, width: int) -> str:
    """Left-extend per IEEE 1364: a leading 0/1 pads with 0, a leading x/z pads with itself."""
    bits = bits.lower()
    if width and len(bits) < width:
        bits = (("0" if bits[:1] in ("0", "1") else bits[:1]) * (width - len(bits))) + bits
    return bits[-width:] if width and len(bits) > width else bits


def value_int(v: str) -> int | None:
    return int(v, 2) if v and set(v) <= {"0", "1"} else None


def value_hex(v: str) -> str | None:
    n = value_int(v)
    return None if n is None or len(v) <= 1 else "0x%X" % n


def parse_request_value(raw: object, width: int) -> str:
    """The comparison value from a request: 0/1/x/z, binary ('0b0101'), hex ('0x1F') or decimal, as a width-bit string."""
    width = max(int(width), 1)
    if isinstance(raw, bool):
        raw = "1" if raw else "0"
    s = str(raw).strip().lower()
    if s in ("x", "z"):
        return s * width
    if re.fullmatch(r"(0b|b)[01]{1,4096}", s):
        bits = s[2:] if s.startswith("0b") else s[1:]
    elif re.fullmatch(r"0x[0-9a-f]{1,1024}", s):
        bits = format(int(s, 16), "b")
    elif re.fullmatch(r"\d{1,1200}", s):
        bits = format(int(s, 10), "b")
    else:
        raise VcdError("value must be 0, 1, x, z, a binary string (0b0101), hex (0x1F) or a decimal number")
    if len(bits.lstrip("0") or "0") > width:
        raise VcdError("value does not fit the signal width")
    return bits.zfill(width)[-width:]


def _same(a: str, b: str) -> bool:
    if a == b:
        return True
    ia, ib = value_int(a), value_int(b)
    return ia is not None and ia == ib


# ---- timescale ------------------------------------------------------------------------------------------------------
def tick_seconds(timescale: str | None) -> float | None:
    m = _TS.match(timescale or "")
    return int(m.group(1)) * _UNITS[m.group(2).lower()] if m else None


def to_ticks(raw: object, tick_s: float | None, what: str) -> int:
    """A time argument as integer ticks: an int/digit string is raw ticks; '50ns' needs a known timescale."""
    if isinstance(raw, bool):
        raise VcdError(f"{what} must be a number of ticks or a time like '50ns'")
    if isinstance(raw, int):
        if raw < 0 or raw > 10 ** 18:
            raise VcdError(f"{what} is out of range")
        return raw
    if isinstance(raw, float):
        if raw != raw or raw < 0 or raw > 1e18:
            raise VcdError(f"{what} is out of range")
        return int(raw)
    s = str(raw).strip()
    if _INT_TICKS.match(s):
        return int(s)
    m = _TIME_UNIT.match(s)
    if not m:
        raise VcdError(f"{what} must be a number of ticks or a time like '50ns'")
    if not tick_s:
        raise VcdError("this file has no usable $timescale, so give times as plain tick numbers")
    t = float(m.group(1)) * _UNITS[m.group(2).lower()] / tick_s
    if t > 1e18:
        raise VcdError(f"{what} is out of range")
    return int(round(t))


# ---- parsing --------------------------------------------------------------------------------------------------------
class Header:
    def __init__(self) -> None:
        self.timescale: str | None = None
        self.version = ""
        self.date = ""
        self.signals: list[dict] = []       # {name, id, type, width}
        self.by_id: dict[str, list[int]] = {}
        self.truncated = False
        self.lines = 0
        self.body_offset = 0


def _tokens(line: bytes) -> list[str]:
    return line.decode("latin-1", "replace").split()


def read_header(f) -> Header:
    """Parse declarations up to ``$enddefinitions``; leaves ``f`` positioned at the first body line."""
    h = Header()
    scope: list[str] = []
    cmd: str | None = None
    args: list[str] = []
    while True:
        line = f.readline()
        if not line:
            raise VcdError("not a VCD file: no $enddefinitions found")
        h.lines += 1
        if h.lines > MAX_HEADER_LINES:
            raise VcdError("VCD header is too long")
        for tok in _tokens(line):
            if cmd is None:
                if tok.startswith("$"):
                    cmd, args = tok.lower(), []
                    if cmd == "$enddefinitions":
                        cmd = "$enddefinitions"
                elif tok:
                    if h.lines == 1 and not h.signals:
                        raise VcdError("not a VCD file")
                continue
            if tok.lower() == "$end":
                _decl(h, scope, cmd, args)
                done = cmd == "$enddefinitions"
                cmd = None
                if done:
                    return h
                continue
            if len(args) < 64:
                args.append(tok)


def _decl(h: Header, scope: list[str], cmd: str, args: list[str]) -> None:
    if cmd == "$timescale":
        h.timescale = "".join(args)[:12] or None
    elif cmd == "$version":
        h.version = " ".join(args)[:160]
    elif cmd == "$date":
        h.date = " ".join(args)[:80]
    elif cmd == "$scope" and len(args) >= 2:
        scope.append(args[1][:MAX_NAME])
    elif cmd == "$upscope":
        if scope:
            scope.pop()
    elif cmd == "$var" and len(args) >= 4:
        if len(h.signals) >= MAX_SIGNALS:
            h.truncated = True
            return
        try:
            width = int(args[1])
        except ValueError:
            return
        if not 0 < width <= 100_000:
            return
        name = args[3] + ("".join(args[4:]) if len(args) > 4 else "")
        sig = {"name": ".".join(scope + [name]), "id": args[2], "type": args[0].lower()[:12], "width": width}
        h.by_id.setdefault(args[2], []).append(len(h.signals))
        h.signals.append(sig)


def _name_match(full: str, q: str) -> bool:
    base = full.split("[")[0]
    return base == q or base.endswith("." + q) or full.endswith("." + q)


def select(h: Header, names: object) -> list[int]:
    """Resolve requested names to signal indexes: exact full name, else a unique trailing-path match (case-insensitive)."""
    if not isinstance(names, list) or not names:
        raise VcdError("give signals: a list of signal names (use action 'signals' to list them)")
    if len(names) > MAX_SELECT:
        raise VcdError(f"at most {MAX_SELECT} signals per call")
    out: list[int] = []
    for n in names:
        if not isinstance(n, str) or not n.strip() or len(n) > 400:
            raise VcdError("signal names must be non-empty strings")
        q = n.strip().lower()
        exact = [i for i, s in enumerate(h.signals) if s["name"].lower() == q]
        hits = exact or [i for i, s in enumerate(h.signals) if _name_match(s["name"].lower(), q)]
        if not hits:
            raise VcdError(f"no signal named {_clean_name(n)!r} (use action 'signals' to list them)")
        if len(hits) > 1 and not exact and len({h.signals[i]["id"] for i in hits}) == 1:
            hits = hits[:1]         # the same net seen through several scopes (one identifier code)
        if len(hits) > 1 and not exact:
            sample = ", ".join(_clean_name(h.signals[i]["name"]) for i in hits[:5])
            raise VcdError(f"{_clean_name(n)!r} matches several signals ({len(hits)}): {sample}; use the full name")
        if hits[0] not in out:
            out.append(hits[0])
    return out


class _Track:
    __slots__ = ("idx", "width", "value", "before", "changes", "total", "rising", "falling", "first_t", "last_t",
                 "first_eq", "first_ne", "xz", "started")

    def __init__(self, idx: int, width: int) -> None:
        self.idx, self.width = idx, width
        self.value: str | None = None       # current value
        self.before: str | None = None      # value just before t_start
        self.changes: list[tuple[int, str]] = []
        self.total = 0
        self.rising = self.falling = self.xz = 0
        self.first_t = self.last_t = None
        self.first_eq = self.first_ne = None
        self.started = False


def stream(f, h: Header, picks: list[int], t_start: int, t_end: int | None, watch: str | None = None,
           deadline: float | None = None) -> dict:
    """Read the body once. Returns per-pick tracks, the last time seen and whether the scan ended early."""
    tracks: dict[str, list[_Track]] = {}
    all_tracks: list[_Track] = []
    for i in picks:
        t = _Track(i, h.signals[i]["width"])
        all_tracks.append(t)
        tracks.setdefault(h.signals[i]["id"], []).append(t)
    now = 0
    seen_time = 0
    lines = 0
    in_comment = False
    stopped = None
    deadline = deadline if deadline is not None else time.monotonic() + TIME_BUDGET_S

    def start(t: _Track) -> None:
        # entering the window: the value so far becomes "before"; the window starts there
        if not t.started:
            t.started = True
            t.before = t.value
            if watch is not None and t.value is not None:
                _watch(t, t_start, t.value)

    def _watch(t: _Track, when: int, v: str) -> None:
        if _same(v, watch):
            if t.first_eq is None:
                t.first_eq = when
        elif t.first_ne is None:
            t.first_ne = when

    def change(t: _Track, when: int, v: str) -> None:
        if when < t_start:
            t.value = v
            return
        start(t)
        prev = t.value
        t.value = v
        t.total += 1
        if t.first_t is None:
            t.first_t = when
        t.last_t = when
        if len(t.changes) < MAX_CHANGES:
            t.changes.append((when, v))
        if t.width == 1:
            if prev == "0" and v == "1":
                t.rising += 1
            elif prev == "1" and v == "0":
                t.falling += 1
        if "x" in v or "z" in v:
            t.xz += 1
        if watch is not None:
            _watch(t, when, v)

    for raw in f:
        lines += 1
        if lines > MAX_LINES:
            stopped = "line budget"
            break
        if lines & 0xFFF == 0 and time.monotonic() > deadline:
            stopped = "time budget"
            break
        toks = raw.decode("latin-1", "replace").split()
        i = 0
        n = len(toks)
        while i < n:
            tok = toks[i]
            i += 1
            if in_comment:
                if tok.lower() == "$end":
                    in_comment = False
                continue
            c = tok[0]
            if c == "#":
                try:
                    tm = int(tok[1:])
                except ValueError:
                    continue
                if tm < 0:
                    continue
                if t_end is not None and tm > t_end:
                    stopped = "t_end"
                    break
                now = tm
                seen_time = max(seen_time, tm)
            elif c == "$":
                lc = tok.lower()
                if lc in ("$comment", "$version", "$date", "$timescale"):
                    in_comment = True
                continue
            elif c in "bB" and len(tok) > 1 and i < n:
                ident = toks[i]
                i += 1
                for t in tracks.get(ident, ()):
                    change(t, now, norm_vector(tok[1:], t.width))
            elif c in "rR" and len(tok) > 1 and i < n:
                ident = toks[i]
                i += 1
                for t in tracks.get(ident, ()):
                    change(t, now, "r" + tok[1:25])
            elif c in _SCALARS and len(tok) > 1:
                for t in tracks.get(tok[1:], ()):
                    change(t, now, norm_scalar(c))
        if stopped == "t_end":
            break
    for t in all_tracks:
        start(t)        # a window entirely after the last change still has its 'before' value
    return {"tracks": all_tracks, "last_time": seen_time, "stopped": stopped, "lines": lines}


# ---- queries --------------------------------------------------------------------------------------------------------
def _fmt(v: str | None) -> dict | None:
    if v is None:
        return None
    d: dict = {"v": v[:80]}
    hx = value_hex(v)
    if hx:
        d["hex"] = hx
    return d


def _sig_out(h: Header, t: _Track) -> dict:
    s = h.signals[t.idx]
    return {"name": _clean_name(s["name"]), "width": s["width"], "type": s["type"]}


def _open(path: str):
    try:
        size = os.stat(path).st_size
    except OSError as e:
        raise VcdError(f"cannot read the file ({type(e).__name__})") from e
    if size > MAX_BYTES:
        raise VcdError(f"the VCD file is too large for this tool ({size // (1024 * 1024)} MB; limit "
                       f"{MAX_BYTES // (1024 * 1024)} MB)")
    try:
        return open(path, "rb")
    except OSError as e:
        raise VcdError(f"cannot read the file ({type(e).__name__})") from e


def query(path: str, req: dict) -> dict:
    """Run one request against ``path`` (in-process; ``run_isolated`` calls this in a child)."""
    action = req.get("action")
    if action not in ACTIONS:
        raise VcdError(f"action must be one of {', '.join(ACTIONS)}")
    with _open(path) as f:
        h = read_header(f)
        tick_s = tick_seconds(h.timescale)
        base = {"timescale": h.timescale, "date": _clean_name(h.date), "version": _clean_name(h.version),
                "signal_count": len(h.signals), "time_unit": "ticks of the file's $timescale"}
        if h.truncated:
            base["definitions_truncated"] = True
        if action == "signals":
            return {**base, **_list_signals(h, req)}
        names = req.get("signals")
        if action in ("edges", "assert") and req.get("signal"):
            names = [req.get("signal")]
        picks = select(h, names)
        t0 = to_ticks(req.get("t_start", 0), tick_s, "t_start")
        t1 = req.get("t_end")
        if action == "value_at":
            at = to_ticks(req.get("time", req.get("t_start")), tick_s, "time")
            t0 = t1 = at
        else:
            t1 = None if t1 in (None, "") else to_ticks(t1, tick_s, "t_end")
            if t1 is not None and t1 < t0:
                raise VcdError("t_end must not be before t_start")
        watch = None
        if action == "assert":
            if len(picks) != 1:
                raise VcdError("assert checks one signal")
            if str(req.get("expect") or "always").lower() != "stable":
                watch = parse_request_value(req.get("value"), h.signals[picks[0]]["width"])
        res = stream(f, h, picks, t0, t1, watch)
    out = {**base, "action": action, "t_start": t0, "t_end": t1, "last_time_in_file": res["last_time"]}
    if res["stopped"] in ("line budget", "time budget"):
        out["partial"] = f"stopped at the {res['stopped']}; results cover only the part of the file read"
    sigs = []
    for t in res["tracks"]:
        info = _sig_out(h, t)
        if action == "value_at":
            v = t.value
            info["value"] = _fmt(v)
        elif action == "changes":
            info["value_before"] = _fmt(t.before)
            info["changes"] = [{"t": tm, **(_fmt(v) or {})} for tm, v in t.changes]
            info["total_changes"] = t.total
            if t.total > len(t.changes):
                info["truncated"] = True
        elif action == "edges":
            info.update(_edges(t))
        else:
            info.update(_assert(t, req, watch))
        sigs.append(info)
    out["signals"] = sigs
    return out


def _list_signals(h: Header, req: dict) -> dict:
    flt = str(req.get("filter") or "").strip().lower()[:100]
    try:
        limit = max(1, min(int(req.get("limit") or 200), 1000))
    except (TypeError, ValueError):
        limit = 200
    rows = [{"name": _clean_name(s["name"]), "width": s["width"], "type": s["type"]}
            for s in h.signals if not flt or flt in s["name"].lower()]
    out = {"action": "signals", "matched": len(rows), "signals": rows[:limit]}
    if len(rows) > limit:
        out["truncated"] = True
    return out


def _edges(t: _Track) -> dict:
    if t.width != 1:
        return {"error": "edges applies to 1-bit signals; use changes for buses"}
    rise = [tm for (tm, v), (pm, pv) in zip(t.changes[1:], t.changes) if pv == "0" and v == "1"]
    if t.changes and t.before == "0" and t.changes[0][1] == "1":
        rise.insert(0, t.changes[0][0])
    d: dict = {"rising": t.rising, "falling": t.falling, "unknown_or_highz_changes": t.xz,
               "first_rising_times": rise[:20], "value_before": _fmt(t.before)}
    gaps = sorted(b - a for a, b in zip(rise, rise[1:]) if b > a)
    if gaps:
        d["median_rising_interval"] = gaps[len(gaps) // 2]
        d["rising_interval_range"] = [gaps[0], gaps[-1]]
    if t.total > len(t.changes):
        d["truncated"] = True
    return d


def _assert(t: _Track, req: dict, watch: str) -> dict:
    mode = str(req.get("expect") or "always").lower()
    if mode not in ("always", "never", "eventually", "stable"):
        raise VcdError("expect must be always, never, eventually or stable")
    if mode == "stable":
        return {"expect": mode, "passed": t.total == 0, "changes_in_window": t.total,
                "first_change_time": t.first_t}
    eq, ne = t.first_eq, t.first_ne
    watch = watch or ""
    if mode == "always":
        return {"expect": mode, "value": watch, "passed": ne is None and (eq is not None or t.value is not None),
                "first_violation_time": ne}
    if mode == "never":
        return {"expect": mode, "value": watch, "passed": eq is None, "first_violation_time": eq}
    return {"expect": mode, "value": watch, "passed": eq is not None, "first_time_equal": eq}


# ---- isolated execution ---------------------------------------------------------------------------------------------
def child_env() -> dict[str, str]:
    env = {k: v for k, v in ((k, os.environ.get(k)) for k in _ENV_ALLOW) if v}
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def main(path: str, req_json: str) -> None:
    """Child entry point: limit this process, run the query, print ONE JSON line."""
    def emit(o: dict) -> None:
        sys.stdout.write(json.dumps(o))
        sys.stdout.flush()
    from hub.sandbox import job
    ok, _detail = job.apply_limits(CHILD_MEMORY_MB << 20, 2, CHILD_CPU_S)
    if not ok:      # fail closed: an unlimited parser is not run
        emit({"ok": False, "error": "the VCD reader could not be limited"})
        return
    try:
        emit({"ok": True, "result": query(path, json.loads(req_json))})
    except VcdError as e:
        emit({"ok": False, "error": str(e)[:300]})
    except MemoryError:
        emit({"ok": False, "error": "the VCD file needed too much memory"})
    except Exception as e:  # noqa: BLE001 - never a traceback with file content
        emit({"ok": False, "error": type(e).__name__})


_inprocess = False


def set_inprocess(flag: bool) -> None:
    """Test seam: run queries in this interpreter (no child). Production never sets it."""
    global _inprocess
    _inprocess = bool(flag)


def run_isolated(path: str, req: dict, timeout: float | None = None) -> dict:
    """Blocking. Returns the query result dict; raises ``VcdError`` with a safe message."""
    wall = WALL_S if timeout is None else timeout
    if _inprocess or getattr(sys, "frozen", False):
        try:
            return query(path, req)
        except MemoryError:
            raise VcdError("the VCD file needed too much memory") from None
    if not _SLOTS.acquire(timeout=min(5.0, wall)):
        raise VcdError("busy reading other waveform files; try again in a moment")
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run([sys.executable, "-I", "-c", _BOOT, ROOT, path, json.dumps(req)],
                                  capture_output=True, timeout=wall, stdin=subprocess.DEVNULL, creationflags=flags,
                                  env=child_env())
        except subprocess.TimeoutExpired:
            raise VcdError(f"reading took longer than {wall:g}s and was stopped") from None
        except OSError:
            raise VcdError("the VCD reader could not start") from None
        if proc.returncode != 0 or not proc.stdout or len(proc.stdout) > MAX_OUT:
            raise VcdError("the VCD reader failed (it may have run out of memory)")
        try:
            data = json.loads(proc.stdout.decode("utf-8", "replace"))
        except ValueError:
            raise VcdError("the VCD reader returned garbage") from None
        if not data.get("ok"):
            raise VcdError(str(data.get("error") or "unreadable")[:300])
        return data["result"]
    finally:
        _SLOTS.release()
