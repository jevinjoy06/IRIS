"""R2-15 K2: run an owner skill (a validated, pinned, approved manifest) and expose it as the tool ``skill__<name>``.

A skill is a step list and nothing else. This module only
* fills the declared slots (typed, bounded, no unknown names),
* substitutes them into the step arguments (single pass; a value that lands in a path argument may not contain a
  separator, ``..`` or a drive, so a slot can never walk out of the folders the owner approved), and
* hands the steps to ``hub.scenes.runner.run_steps``, so EVERY step goes through the normal tool gate: a risky step
  shows its confirmation card, an unattended run may only use the read-only allowlist (fail closed), and local-only
  mode blocks cloud steps in ``registry.async_dispatch`` exactly as for a typed request.
Nothing here executes code or reads a file other than through the loader (SHA-256 pin re-checked on every run).
Three failures in a row disable the skill (``loader.record_failure``); the owner re-enables it.
"""
from __future__ import annotations

import json
import logging
import math
import re
from datetime import date
from typing import Any

from hub.scenes import runner as scene_runner
from hub.skills import loader
from hub.skills import manifest as mf

log = logging.getLogger("iris.skills")

PREFIX = "skill__"
MAX_SLOT_TEXT = 100
_SAFE_SEGMENT = re.compile(r"^[\w][\w .,()+-]{0,99}$")
_DECLINE_NOTES = ("declined", "timed out", "nobody", "refused", "local-only", "unavailable")


class SlotError(ValueError):
    """Bad or missing slot values; the message is safe to say to the owner."""


def tool_name(name: str) -> str:
    return PREFIX + name


def skill_of(tool: object) -> str | None:
    if isinstance(tool, str) and tool.startswith(PREFIX) and mf.SLUG.match(tool[len(PREFIX):]):
        return tool[len(PREFIX):]
    return None


# ------------------------------------------------------------------ slots
def _clean_value(name: str, spec: dict, v: Any) -> Any:
    typ = spec["type"]
    label = spec.get("label") or name
    if typ == "number":
        if isinstance(v, bool):
            raise SlotError(f"{label} must be a number")
        try:
            n = float(v) if not isinstance(v, (int, float)) else v
        except (TypeError, ValueError):
            raise SlotError(f"{label} must be a number") from None
        if not math.isfinite(n):
            raise SlotError(f"{label} must be a number")
        return int(n) if float(n).is_integer() else n
    if not isinstance(v, (str, int, float)) or isinstance(v, bool):
        raise SlotError(f"{label} must be text")
    t = str(v).strip()
    if not t or len(t) > MAX_SLOT_TEXT or re.search(r"[\x00-\x1f\x7f]", t):
        raise SlotError(f"{label} must be 1 to {MAX_SLOT_TEXT} characters of plain text")
    if typ == "date":
        try:
            date.fromisoformat(t)
        except ValueError:
            raise SlotError(f"{label} must be a date like 2026-11-20") from None
    if typ == "choice" and t not in spec.get("choices", []):
        raise SlotError(f"{label} must be one of: {', '.join(spec.get('choices', []))}")
    return t


def fill_slots(m: dict, supplied: object) -> dict:
    """Validated slot values (supplied, else default). Raises SlotError listing what is missing or wrong."""
    given = supplied if isinstance(supplied, dict) else {}
    slots = m.get("slots") or {}
    extra = [k for k in given if k not in slots]
    if extra:
        raise SlotError(f"this skill has no slot called {str(extra[0])[:30]!r}")
    out, missing = {}, []
    for name, spec in slots.items():
        if given.get(name) is not None:
            out[name] = _clean_value(name, spec, given[name])
        elif "default" in spec:
            out[name] = _clean_value(name, spec, spec["default"])
        elif spec.get("required", True):
            missing.append(spec.get("label") or name)
        # an optional slot with no value substitutes as an empty string below
    if missing:
        raise SlotError("I still need: " + ", ".join(missing))
    return out


def _sub_string(tool: str, key: str | None, s: str, values: dict, slots: dict) -> Any:
    holders = mf.PLACEHOLDER.findall(s)
    if not holders:
        return s
    pathy = mf._looks_like_path(key, s) or tool.startswith("notes_")
    whole = mf.PLACEHOLDER.fullmatch(s)
    if whole and slots[whole[1]]["type"] == "number" and whole[1] in values and not pathy:
        return values[whole[1]]

    def one(match: re.Match) -> str:
        v = str(values.get(match[1], ""))
        if pathy and v and (".." in v or not _SAFE_SEGMENT.match(v)):
            raise SlotError("that value cannot be used as part of a file name")
        return v
    return mf.PLACEHOLDER.sub(one, s)


def _sub(tool: str, v: Any, values: dict, slots: dict, key: str | None = None) -> Any:
    if isinstance(v, str):
        return _sub_string(tool, key, v, values, slots)
    if isinstance(v, dict):
        return {k: _sub(tool, x, values, slots, str(k)) for k, x in v.items()}
    if isinstance(v, list):
        return [_sub(tool, x, values, slots, key) for x in v]
    return v


def build_steps(m: dict, values: dict) -> list[dict]:
    slots = m.get("slots") or {}
    return [{"tool": st["tool"], "args": _sub(st["tool"], st["args"], values, slots)} for st in m["steps"]]


# ------------------------------------------------------------------ lookup
def _active(manifests: dict | None = None) -> dict[str, dict]:
    return manifests if manifests is not None else loader.active()


def egress_of(tool: str) -> str:
    """Egress class of ``skill__<name>`` for local-only mode: the manifest's declared class; anything doubtful is cloud."""
    name = skill_of(tool)
    try:
        m = _active().get(name) if name else None
    except Exception as e:  # noqa: BLE001 - cannot tell: cloud (blocked in local-only mode)
        log.debug("skill egress lookup failed: %s", type(e).__name__)
        return "cloud"
    return "local" if m and m["permissions"]["egress"] == "local" else "cloud"


def definitions(manifests: dict | None = None) -> list[dict]:
    """Tool schemas for the approved skills (only the model-visible bits: name, title, slot names and types)."""
    try:
        active = _active(manifests)
    except Exception as e:  # noqa: BLE001 - skills are optional
        log.debug("skills unavailable: %s", type(e).__name__)
        return []
    defs = []
    for name, m in sorted(active.items()):
        props, req = {}, []
        for sname, spec in m["slots"].items():
            p: dict = {"type": "number" if spec["type"] == "number" else "string", "description": spec["label"]}
            if spec["type"] == "choice":
                p["enum"] = list(spec["choices"])
            props[sname] = p
            if spec.get("required", True) and "default" not in spec:
                req.append(sname)
        defs.append({"type": "function", "function": {
            "name": tool_name(name),
            "description": f"Owner skill '{m['title']}': {m['description'] or 'a saved routine'}. Runs its saved steps; "
                           "anything that changes something still asks the user first.",
            "parameters": {"type": "object", "properties": props, "required": req}}})
    return defs


def schema_for(tool: str) -> dict | None:
    return next((d["function"]["parameters"] for d in definitions() if d["function"]["name"] == tool), None)


# ------------------------------------------------------------------ phrases
def match_phrase(text: object, manifests: dict | None = None) -> tuple[str, dict] | None:
    """(skill name, slots) for a spoken trigger phrase, else None. A phrase matches the WHOLE utterance, or the
    utterance is the phrase followed by the value of the skill's single text/choice slot ("study for physics")."""
    raw = " ".join(str(text or "").split())
    if not raw or len(raw) > 160:
        return None
    try:
        active = _active(manifests)
    except Exception as e:  # noqa: BLE001 - a store problem means no match
        log.debug("skill phrase lookup failed: %s", type(e).__name__)
        return None
    words = raw.split(" ")
    for k in range(len(words), 0, -1):
        head = mf._norm_phrase(" ".join(words[:k]))
        rest = " ".join(words[k:])
        for name, m in active.items():
            if head not in m["phrases"]:
                continue
            if not rest:
                return name, {}
            slots = m["slots"]
            if len(slots) == 1:
                (sname, spec), = slots.items()
                if spec["type"] in ("text", "choice", "date"):
                    return name, {sname: rest}
    return None


def snippet_for(text: object, manifests: dict | None = None) -> str:
    """The owner's snippet of the skill whose phrase triggers on ``text`` (appended to triage by the caller)."""
    hit = match_phrase(text, manifests)
    if hit is None:
        return ""
    return (_active(manifests).get(hit[0]) or {}).get("snippet", "")


# ------------------------------------------------------------------ run
def _counts_as_failure(res: dict) -> bool:
    if res.get("ok") or res.get("completed") == res.get("total"):
        return False
    note = str((res.get("steps") or [{}])[-1].get("note", "")).lower()
    return not any(w in note for w in _DECLINE_NOTES)


async def run_skill(name: object, slots: object = None, *, ws: Any = None, confirmer: Any = None,
                    device: str | None = None, unattended: bool | None = None, dispatch=None,
                    manifests: dict | None = None) -> dict:
    """Run the approved skill ``name``. Returns the scene-runner summary (ok / summary / per-step ok + note only)."""
    try:
        active = _active(manifests)
    except Exception as e:  # noqa: BLE001
        log.warning("skills unreadable: %s", type(e).__name__)
        return {"ok": False, "error": "could not read your skills"}
    m = active.get(name) if isinstance(name, str) else None
    if m is None:
        return {"ok": False, "error": f"no approved skill called {str(name)[:40]!r}; approve it in the Skills view"}
    try:
        values = fill_slots(m, slots)
        steps = build_steps(m, values)
    except SlotError as e:
        needs = [{"name": n, "label": s["label"], "type": s["type"], **({"choices": s["choices"]} if "choices" in s else {})}
                 for n, s in m["slots"].items()]
        return {"ok": False, "error": str(e), "needs": needs}
    scene = {"name": m["name"], "title": m["title"], "steps": steps}
    res = await scene_runner.run_steps(scene, ws=ws, confirmer=confirmer, device=device, unattended=unattended,
                                       dispatch=dispatch)
    if manifests is None:      # persist health only for real runs (never for an injected table)
        try:
            if res.get("ok"):
                loader.record_success(m["name"])
            elif _counts_as_failure(res):
                loader.record_failure(m["name"], res.get("error", ""))
        except Exception as e:  # noqa: BLE001 - bookkeeping must not break the run
            log.warning("skill health not recorded: %s", type(e).__name__)
    return json.loads(json.dumps(res, default=str))


async def run_tool(tool: str, args: dict, ws: Any = None, device: str | None = None, confirmer: Any = None) -> dict:
    """Entry used by ``registry.async_dispatch`` for ``skill__<name>`` (live ws/confirmer so every step asks as usual)."""
    name = skill_of(tool)
    if name is None:
        return {"ok": False, "error": f"unknown tool: {tool}"}
    return await run_skill(name, args if isinstance(args, dict) else {}, ws=ws, confirmer=confirmer, device=device)


# ------------------------------------------------------------------ pending skills (asked for, not yet approved)
_LEAD = re.compile(r"^(?:(?:please|can you|could you|would you|will you|i want to|i would like to|i'd like to|i need to|"
                   r"lets|let s|let us|go ahead and|time to|help me|run|do|start|set up|setup|begin|kick off|launch|"
                   r"open|use|give me|make|create|run me|get me|put together|plan|prep|prepare)\s+)+")
_ART = re.compile(r"^(?:a|an|the|my|some|me|up)\s+")


def pending_hit(text: object, skills: list[dict] | None = None) -> dict | None:
    """The skill the owner just asked for when it exists but is still ``pending`` approval (new or edited), else None.

    The request must BE the trigger phrase, optionally with a leading action ("set up a study session", "please run my
    meal plan"): a sentence that merely mentions a phrase ("how was my study session") is not a request. Pure text
    matching, no model call; nothing here approves or runs anything."""
    raw = " ".join(str(text or "").split())
    if not raw or len(raw) > 160:
        return None
    try:
        rows = skills if skills is not None else loader.scan()
    except Exception as e:  # noqa: BLE001 - a store problem means no match
        log.debug("pending skill lookup failed: %s", type(e).__name__)
        return None
    norm = mf._norm_phrase(raw)
    cand = _LEAD.sub("", norm)
    cand = _ART.sub("", cand)
    cand = _ART.sub("", cand)
    for s in rows:
        m = s.get("manifest")
        if not m or s.get("status") != "pending":
            continue
        for ph in m["phrases"]:
            if norm == ph or cand == ph or cand == _ART.sub("", ph):
                return {"name": s["name"], "title": m["title"], "phrase": ph}
    return None
