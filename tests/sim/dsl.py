"""Scenario DSL (design section 10.3): load + validate YAML scenarios with ``file:line`` errors.

    sc = load_scenario("tests/sim/scenarios/v1_battery.yaml")   # -> Scenario
    sc.data    # the plain dict the Harness consumes
    sc.line("expect", 0)   # source line of a node, for messages

Errors raise ``ScenarioError("path:LINE: message")``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

TOP_KEYS = {"id", "tags", "desc", "clock", "fleet", "calendar", "model", "settings", "timeline", "expect",
            "web", "files", "scheduler", "until", "labels"}
TIMELINE_KINDS = {"signal", "context", "device", "say", "routines_tick", "autonomy", "goal", "chaos"}
MATCHER_KINDS = {"utterance", "card", "decision", "tool_call", "tool_result", "confirmation", "signal",
                 "activity", "device", "state", "autonomy", "presence", "goal", "audit"}
WINDOW_KEYS = {"during", "by"}
COUNT_KEYS = {"none", "one", "at_least"}
SIGNAL_LABELS = {"expect_interrupt", "deadline"}


class ScenarioError(ValueError):
    pass


@dataclass
class Scenario:
    id: str
    tags: list[str]
    data: dict
    path: str = "<memory>"
    lines: dict = field(default_factory=dict)

    def line(self, *path: Any) -> int:
        while path and tuple(path) not in self.lines:
            path = path[:-1]
        return self.lines.get(tuple(path), 1)

    @property
    def expect(self) -> list[dict]:
        return self.data.get("expect") or []


# ---------------------------------------------------------------------------- loading with line numbers

def _build(node: yaml.Node, path: tuple, lines: dict) -> Any:
    lines[path] = node.start_mark.line + 1
    if isinstance(node, yaml.MappingNode):
        out = {}
        for k, v in node.value:
            key = yaml.SafeLoader.construct_object(_L, k, deep=True)
            lines[path + (key,)] = k.start_mark.line + 1
            out[key] = _build(v, path + (key,), lines)
        return out
    if isinstance(node, yaml.SequenceNode):
        return [_build(v, path + (i,), lines) for i, v in enumerate(node.value)]
    return yaml.SafeLoader.construct_object(_L, node, deep=True)


_L = yaml.SafeLoader("")


def parse_yaml(text: str, path: str = "<memory>") -> tuple[Any, dict]:
    try:
        node = yaml.compose(text, Loader=yaml.SafeLoader)
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        raise ScenarioError(f"{path}:{(mark.line + 1) if mark else 1}: invalid YAML: "
                            f"{getattr(e, 'problem', e)}") from e
    if node is None:
        raise ScenarioError(f"{path}:1: empty scenario")
    lines: dict = {}
    return _build(node, (), lines), lines


# ---------------------------------------------------------------------------------------- validation

class _V:
    def __init__(self, path: str, lines: dict) -> None:
        self.path, self.lines = path, lines

    def err(self, where: tuple, msg: str) -> ScenarioError:
        p = where
        while p and p not in self.lines:
            p = p[:-1]
        return ScenarioError(f"{self.path}:{self.lines.get(p, 1)}: {msg}")

    def need(self, cond: bool, where: tuple, msg: str) -> None:
        if not cond:
            raise self.err(where, msg)


def _is_time(v: Any) -> bool:
    return isinstance(v, str) and (len(v) >= 4 and ":" in v)


def validate(data: Any, path: str = "<memory>", lines: "dict | None" = None) -> Scenario:
    v = _V(path, lines or {})
    v.need(isinstance(data, dict), (), "scenario must be a mapping")
    for k in data:
        v.need(k in TOP_KEYS, (k,), f"unknown key {k!r} (allowed: {', '.join(sorted(TOP_KEYS))})")
    v.need(isinstance(data.get("id"), str) and data["id"].strip(), ("id",), "id is required (a non-empty string)")
    tags = data.get("tags", [])
    v.need(isinstance(tags, list) and all(isinstance(t, str) for t in tags), ("tags",), "tags must be a list of strings")
    clk = data.get("clock", {})
    v.need(isinstance(clk, dict) and set(clk) <= {"start", "tz"}, ("clock",), "clock takes only start and tz")
    if "tz" in clk:
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(str(clk["tz"]))
        except Exception:  # noqa: BLE001 - unknown zone name
            raise v.err(("clock", "tz"), f"unknown timezone {clk['tz']!r}") from None
    for i, d in enumerate(data.get("fleet") or []):
        v.need(isinstance(d, dict) and isinstance(d.get("id"), str), ("fleet", i), "fleet entries need a string id")
    model = data.get("model", {})
    v.need(isinstance(model, dict), ("model",), "model must map names to lists of rules")
    for name, rules in model.items():
        v.need(isinstance(rules, list), ("model", name), f"model.{name} must be a list of rules")
        for i, r in enumerate(rules):
            v.need(isinstance(r, dict) and "return" in r, ("model", name, i), "each model rule needs a 'return'")
            v.need(isinstance(r.get("when", {}), dict), ("model", name, i, "when"), "'when' must be a mapping")
    for i, e in enumerate(data.get("calendar") or []):
        v.need(isinstance(e, dict) and {"title", "start", "end"} <= set(e), ("calendar", i),
               "calendar events need title, start, end")
    for i, e in enumerate(data.get("timeline") or []):
        v.need(isinstance(e, dict) and _is_time(str(e.get("at", ""))), ("timeline", i),
               "timeline entries need an 'at' time (HH:MM or ISO)")
        kinds = [k for k in e if k in TIMELINE_KINDS]
        v.need(len(kinds) == 1, ("timeline", i),
               f"timeline entry needs exactly one of {sorted(TIMELINE_KINDS)} (got {kinds or 'none'})")
        extra = set(e) - TIMELINE_KINDS - {"at", "device", "voice"} - SIGNAL_LABELS
        v.need(not extra, ("timeline", i, sorted(extra)[0] if extra else "at"), f"unknown timeline key {sorted(extra)}")
        if "signal" in e:
            v.need(isinstance(e["signal"], dict) and "key" in e["signal"], ("timeline", i, "signal"),
                   "signal needs a key")
        if "context" in e:
            v.need(isinstance(e["context"], dict) and "device" in e["context"], ("timeline", i, "context"),
                   "context needs a device")
    for i, ex in enumerate(data.get("expect") or []):
        _validate_expect(ex, v, ("expect", i))
    return Scenario(id=data["id"], tags=list(tags), data=data, path=path, lines=v.lines)


def _validate_matcher(m: Any, v: _V, where: tuple) -> None:
    v.need(isinstance(m, dict), where, "a matcher must be a mapping like {utterance: any}")
    kinds = [k for k in m if k in MATCHER_KINDS]
    v.need(len(kinds) == 1, where, f"matcher needs exactly one of {sorted(MATCHER_KINDS)} (got {kinds or 'none'})")
    spec = m[kinds[0]]
    v.need(spec == "any" or isinstance(spec, dict), where + (kinds[0],), f"{kinds[0]} must be 'any' or a mapping")


def _validate_expect(ex: Any, v: _V, where: tuple) -> None:
    v.need(isinstance(ex, dict), where, "an expectation must be a mapping")
    if "always" in ex:
        v.need(set(ex) == {"always"} and isinstance(ex["always"], dict), where,
               "'always' takes a mapping of metric: value and nothing else")
        return
    v.need(not (WINDOW_KEYS & set(ex)) or len(WINDOW_KEYS & set(ex)) == 1, where, "use either 'during' or 'by'")
    counts = [k for k in ex if k in COUNT_KEYS]
    v.need(len(counts) == 1, where, f"expectation needs exactly one of {sorted(COUNT_KEYS)} (got {counts or 'none'})")
    v.need(bool(WINDOW_KEYS & set(ex)), where, "expectation needs a window: 'during: [t0, t1]' or 'by: t'")
    unknown = set(ex) - COUNT_KEYS - WINDOW_KEYS
    v.need(not unknown, where + (sorted(unknown)[0] if unknown else "none",), f"unknown key {sorted(unknown)}")
    if "during" in ex:
        d = ex["during"]
        v.need(isinstance(d, list) and len(d) == 2 and all(_is_time(str(t)) for t in d), where + ("during",),
               "'during' must be [start, end] times")
    else:
        v.need(_is_time(str(ex["by"])), where + ("by",), "'by' must be a time")
    _validate_matcher(ex[counts[0]], v, where + (counts[0],))


def load_scenario(path: "str | Path") -> Scenario:
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as e:
        raise ScenarioError(f"{p}:1: cannot read scenario: {e}") from e
    data, lines = parse_yaml(text, str(p))
    return validate(data, str(p), lines)


def load_index(path: "str | Path") -> list[dict]:
    """INDEX.yaml: a list of {id, file, tags}."""
    p = Path(path)
    data, lines = parse_yaml(p.read_text(encoding="utf-8"), str(p))
    v = _V(str(p), lines)
    v.need(isinstance(data, list), (), "INDEX.yaml must be a list of {id, file, tags}")
    for i, e in enumerate(data):
        v.need(isinstance(e, dict) and isinstance(e.get("id"), str) and isinstance(e.get("file"), str), (i,),
               "index entries need string id and file")
    return data
