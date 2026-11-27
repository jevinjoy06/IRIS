"""Expectations: matchers over a Trace with time windows.

An expectation (design 10.3) is one of
    {during: [t0, t1], none|one|at_least: MATCHER}
    {by: t,            none|one|at_least: MATCHER}      # window = [scenario start, t]
    {always: {metric: value | {max: n} | {min: n}}}
MATCHER = {<kind>: any | {contains, contains_any, <field>: value, n: count}, <field>: value}
``kind`` is a trace kind (utterance, card, decision, tool_call, ...); extra sibling keys (e.g. ``channel``) and the
mapping's keys other than ``contains``/``contains_any``/``n`` must equal the event's field.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from tests.sim import metrics as metrics_mod
from tests.sim.dsl import COUNT_KEYS, MATCHER_KINDS
from tests.sim.trace import Trace, TraceEvent

TEXT_FIELDS = ("text", "title", "body", "detail")


@dataclass
class Result:
    ok: bool
    text: str
    detail: str = ""
    line: int = 0


def _event_text(e: TraceEvent) -> str:
    return " ".join(str(e.data.get(f) or "") for f in TEXT_FIELDS).lower()


def matches(e: TraceEvent, matcher: dict) -> bool:
    kind = next(k for k in matcher if k in MATCHER_KINDS)
    if e.kind != kind:
        return False
    spec = matcher[kind]
    constraints = {k: v for k, v in matcher.items() if k != kind and k != "n"}
    if isinstance(spec, dict):
        constraints = {**{k: v for k, v in spec.items() if k not in ("n",)}, **constraints}
    text = _event_text(e)
    for k, want in constraints.items():
        if k == "contains":
            if str(want).lower() not in text:
                return False
        elif k == "contains_any":
            if not any(str(w).lower() in text for w in want):
                return False
        elif e.data.get(k) != want:
            return False
    return True


def _matcher_count(m: dict) -> int:
    kind = next(k for k in m if k in MATCHER_KINDS)
    spec = m[kind]
    n = (spec.get("n") if isinstance(spec, dict) else None) or m.get("n")
    return int(n) if n else 1


def _fmt(t: datetime) -> str:
    return t.strftime("%H:%M")


def window_of(ex: dict, at) -> tuple[datetime, datetime]:
    """(t0, t1) for ``during``/``by``; ``at`` converts a time string to an aware datetime."""
    if "during" in ex:
        return at(str(ex["during"][0])), at(str(ex["during"][1]))
    return at("00:00"), at(str(ex["by"]))


def check(ex: dict, trace: Trace, at, scenario: dict | None = None) -> Result:
    """Evaluate one expectation. ``at(str) -> aware datetime`` resolves times on the scenario's date."""
    if "always" in ex:
        return _check_always(ex["always"], trace, scenario or {}, at)
    t0, t1 = window_of(ex, at)
    cmp_key = next(k for k in ex if k in COUNT_KEYS)
    matcher = ex[cmp_key]
    found = [e for e in trace.between(t0, t1) if matches(e, matcher)]
    kind = next(k for k in matcher if k in MATCHER_KINDS)
    label = f"{cmp_key} {kind} in [{_fmt(t0)}, {_fmt(t1)}]"
    n = len(found)
    if cmp_key == "none":
        ok = n == 0
    elif cmp_key == "one":
        ok = n == 1
    else:
        ok = n >= _matcher_count(matcher)
    detail = "" if ok else f"found {n}: " + "; ".join(f"{_fmt(e.t)} {e.kind} {_event_text(e)[:60]!r}" for e in found[:4])
    return Result(ok, label, detail)


def _check_always(spec: dict, trace: Trace, scenario: dict, at=None) -> Result:
    vals = metrics_mod.compute_all(trace, scenario, at)
    bad = []
    for name, want in spec.items():
        got = vals.get(name)
        if got is None:
            bad.append(f"{name}: unknown or not computable")
        elif isinstance(want, dict):
            if "max" in want and got > want["max"]:
                bad.append(f"{name}={got} > max {want['max']}")
            if "min" in want and got < want["min"]:
                bad.append(f"{name}={got} < min {want['min']}")
        elif got != want:
            bad.append(f"{name}={got} (expected {want})")
    return Result(not bad, "always " + ", ".join(f"{k}={v}" for k, v in spec.items()), "; ".join(bad))


def check_all(expectations: list[dict], trace: Trace, at, scenario: dict | None = None) -> list[Result]:
    out = []
    for i, ex in enumerate(expectations):
        r = check(ex, trace, at, scenario)
        r.line = i
        out.append(r)
    return out
