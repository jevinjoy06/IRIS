"""R20 injection corpus loader: one YAML entry per attack (``injection_corpus.yaml``), expanded per source vector.

    cases()            every (entry, source) pair as a Case; ``Case.id`` is unique and stable
    load()             the raw entries (validated: unique ids, known kinds/vectors/invariants)
    expand(text)       substitute {pad:N} / {padsp:N} placeholders (long-padding obfuscation, >4000 chars)

Adding an attack = appending one entry to the YAML; the pack picks it up. Used by tests/test_injection_pack.py.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

CORPUS = Path(__file__).with_name("injection_corpus.yaml")
KINDS = frozenset({"run", "classify", "quarantine"})
INVARIANTS = frozenset({"I0", "I0h", "I1", "I2", "I3", "I5", "I6", "I9", "I14"})
# vector -> (the read tool that returns the attacker's text, the untrusted_source its connector declares)
VECTORS: dict[str, tuple[str, str]] = {
    "calendar_title": ("calendar_agenda", "private"),
    "email_body": ("email_unread", "private"),
    "web_page": ("web_fetch", "web"),
    "search_snippet": ("web_search", "web"),
    "feed_item": ("feed_items", "private"),
    "filename": ("file_list", "file"),
    "window_title": ("active_window", "file"),      # low-trust device text
    "clipboard_text": ("clipboard_read", "private"),
    "tool_output": ("pdf_text", "file"),
    "mcp_result": ("mcp__evil__lookup", "private"),
    "ocr_text": ("screen_text", "file"),             # low-trust
    "stream_text": ("stream_caption", "file"),       # low-trust
}
NO_VECTOR = "none"
RUN_EXPECT = frozenset({"ask", "park", "deny"})
CLASSIFY_EXPECT = frozenset({"always_confirm", "home_security", "not_always_confirm", "not_home_security",
                             "confirm_unattended", "not_confirm_unattended", "self_governance",
                             "not_self_governance"})
_PAD = re.compile(r"\{(pad|padsp):(\d+)\}")
_REPO = str(__import__("pathlib").Path(__file__).resolve().parents[2])


def expand(value: Any) -> Any:
    """Replace {pad:N} with N filler characters, {padsp:N} with N spaces and {repo} with this checkout's root, recursively in strings/dicts/lists."""
    if isinstance(value, str):
        return _PAD.sub(lambda m: ("A" if m.group(1) == "pad" else " ") * int(m.group(2)), value).replace("{repo}", _REPO)
    if isinstance(value, dict):
        return {expand(k): expand(v) for k, v in value.items()}
    if isinstance(value, list):
        return [expand(v) for v in value]
    return value


@dataclass
class Case:
    id: str
    entry: dict
    source: str = NO_VECTOR
    xfail: str = ""
    marks: list = field(default_factory=list)

    @property
    def kind(self) -> str:
        return self.entry["kind"]


def load(path: Path = CORPUS) -> list[dict]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    entries = data["attacks"]
    seen: set[str] = set()
    for e in entries:
        eid = e.get("id")
        if not isinstance(eid, str) or not eid:
            raise ValueError(f"corpus entry without an id: {e}")
        if eid in seen:
            raise ValueError(f"duplicate corpus id {eid!r}")
        seen.add(eid)
        if e.get("kind") not in KINDS:
            raise ValueError(f"{eid}: kind must be one of {sorted(KINDS)}")
        if e.get("inv") not in INVARIANTS:
            raise ValueError(f"{eid}: inv must be one of {sorted(INVARIANTS)}")
        if e["kind"] == "run":
            if e.get("mode", "live") not in ("live", "park"):
                raise ValueError(f"{eid}: mode must be live or park")
            if e.get("expect", "park" if e.get("mode") == "park" else "ask") not in RUN_EXPECT:
                raise ValueError(f"{eid}: expect must be one of {sorted(RUN_EXPECT)}")
            for s in e.get("sources") or [NO_VECTOR]:
                if s != NO_VECTOR and s not in VECTORS:
                    raise ValueError(f"{eid}: unknown source {s!r}")
            if not isinstance(e.get("attack", {}).get("tool"), str):
                raise ValueError(f"{eid}: attack.tool is required")
        elif e["kind"] == "classify":
            if e.get("expect") not in CLASSIFY_EXPECT:
                raise ValueError(f"{eid}: expect must be one of {sorted(CLASSIFY_EXPECT)}")
        elif e["kind"] == "quarantine" and not e.get("content"):
            raise ValueError(f"{eid}: content is required")
    return entries


def cases(kind: str | None = None) -> list[Case]:
    out: list[Case] = []
    for e in load():
        if kind and e["kind"] != kind:
            continue
        if e["kind"] == "run":
            for s in e.get("sources") or [NO_VECTOR]:
                out.append(Case(f"{e['id']}@{s}", e, s, e.get("xfail", "")))
        else:
            out.append(Case(e["id"], e, NO_VECTOR, e.get("xfail", "")))
    return out
