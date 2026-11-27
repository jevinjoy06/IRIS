"""NF-15 conversation repair intents: a pure, deterministic matcher (no model, no I/O).

Handles the short corrections people say to a voice assistant: "what?", "say that again", "slower",
"shorter", "stop", "never mind", "undo that", "put that on screen". The matcher is deliberately strict:
the WHOLE utterance (minus filler like "hey iris" / "please") has to be a repair phrase, so
"stop the timer" or "what time is it" are never swallowed. ASR noise is tolerated by fuzzy matching
of very short utterances only.
"""
from __future__ import annotations

import difflib
import json
import logging
import re
from dataclasses import dataclass
from typing import Any

from hub.persona import lines

log = logging.getLogger("iris.repair")

ACTIONS = ("repeat", "slower", "faster", "shorter", "stop", "cancel", "undo", "show")

_PHRASES: dict[str, tuple[str, ...]] = {
    "repeat": ("what", "huh", "pardon", "sorry", "say that again", "say it again", "say again",
               "repeat that", "repeat", "repeat it", "come again", "what did you say",
               "what was that", "i didnt catch that", "i didnt hear that", "can you repeat that",
               "could you repeat that", "one more time", "again", "i missed that"),
    "slower": ("slower", "slow down", "speak slower", "talk slower", "too fast", "a bit slower",
               "speak more slowly", "slowly"),
    "faster": ("faster", "speed up", "speak faster", "talk faster", "too slow", "a bit faster"),
    "shorter": ("shorter", "make it shorter", "keep it short", "too long", "be brief", "briefer",
                "short version", "the short version", "just the short version", "tldr", "too long didnt listen"),
    "stop": ("stop", "stop talking", "quiet", "be quiet", "shush", "shh", "silence", "enough",
             "thats enough", "stop it", "hush", "okay stop", "ok stop", "shut up"),
    "cancel": ("never mind", "nevermind", "cancel", "cancel that", "forget it", "forget that",
               "scratch that", "disregard", "ignore that", "dont worry about it", "doesnt matter"),
    "undo": ("undo", "undo that", "take that back", "revert that", "reverse that", "put it back", "undo it"),
    "show": ("put that on screen", "show me that", "show that", "show it on screen", "put it on screen",
             "put that on the screen", "show me on screen", "show that on screen", "display that",
             "show me the text", "can i see that"),
}
# "forget that" is a memory command elsewhere (triage _MEMORY_INTENT): do not steal it.
_NOT_REPAIR = {"forget that"}

_FILLER = re.compile(r"^(?:(?:hey|ok|okay|um|uh|well|no|sorry)\s+)*(?:iris\s+)?(?:please\s+)?")
_TAIL = re.compile(r"(?:\s+(?:please|iris|thanks|thank you|now))+$")

_TABLE: dict[str, str] = {}
for _action, _phrases in _PHRASES.items():
    for _p in _phrases:
        if _p not in _NOT_REPAIR:
            _TABLE[_p] = _action

MAX_WORDS = 6
_FUZZY_MIN = 0.9


@dataclass(frozen=True)
class RepairIntent:
    action: str
    phrase: str


def normalize(text: str) -> str:
    t = (text or "").lower().replace("’", "'")
    t = re.sub(r"[^a-z0-9' ]+", " ", t).replace("'", "")
    t = re.sub(r"\s+", " ", t).strip()
    for _ in range(2):
        t = _FILLER.sub("", t).strip()
        t = _TAIL.sub("", t).strip()
    return t


def match(text: str, state: dict | None = None) -> RepairIntent | None:
    """Return the repair intent for ``text`` or None. ``state`` is optional context:
    ``{"has_last_answer": bool}``; "repeat/shorter/show" need something to act on."""
    t = normalize(text)
    if not t or len(t.split()) > MAX_WORDS or len(t) > 40:
        return None
    action = _TABLE.get(t)
    if action is None and len(t) >= 5:
        close = difflib.get_close_matches(t, [p for p in _TABLE if len(p) >= 5], n=1, cutoff=_FUZZY_MIN)
        if close:
            action, t = _TABLE[close[0]], close[0]
    if action is None:
        return None
    if state is not None and action in ("repeat", "shorter", "show") and not state.get("has_last_answer"):
        return None  # nothing to repeat: let the normal path answer ("what?" as a first message)
    return RepairIntent(action, t)


_ACKS = {
    "slower": "Okay, slower.", "faster": "Okay, faster.", "stop": "", "cancel": "Okay.",
    "undo": lines.variants("undo.none")[0].text, "show": "Here it is.",
}
# Speech-rate multiplier the voice client applies for the rest of the session.
RATE_FACTOR = {"slower": 0.8, "faster": 1.25}


def _first_sentence(text: str) -> str:
    m = re.match(r"\s*(.+?[.!?])(?:\s|$)", text, re.S)
    return (m.group(1) if m else text).strip()


def respond(intent: RepairIntent, last_answer: str | None) -> dict:
    """Frames to send for a repair: ``{"repair": frame, "text": spoken text}``. No model."""
    last = (last_answer or "").strip()
    a = intent.action
    frame: dict = {"type": "repair", "action": a}
    if a in RATE_FACTOR:
        frame["rate_factor"] = RATE_FACTOR[a]
    if a == "repeat":
        text = last
    elif a == "shorter":
        text = _first_sentence(last)
    elif a == "show":
        frame["text"] = last
        text = _ACKS["show"]
    else:
        text = _ACKS.get(a, "")
    return {"repair": frame, "text": text}


# ---------------------------------------------------------------------------------------------------------------
# Scene trigger (NF-08): a saved spoken phrase ("lab mode") that matches an ACTIVE scene EXACTLY runs that scene.
# Matching is a table lookup, never a model call, so a stray sentence cannot start one. The run goes through the
# normal ``scene_run`` dispatch, i.e. the same risk gate and confirmation cards as a typed request.

def scene_trigger(text: str, *, lookup=None) -> str | None:
    """Name of the active scene whose phrase equals ``text``, else None. Store errors mean 'no match'."""
    if not (text or "").strip() or len(text or "") > 80:
        return None
    try:
        if lookup is None:
            from hub.scenes.store import match_phrase as lookup
        scene = lookup(text)
    except Exception:  # noqa: BLE001 - a scene lookup is a nicety: fall back to the normal turn
        return None
    name = scene.get("name") if isinstance(scene, dict) else None
    return name if isinstance(name, str) and name else None


async def run_scene_phrase(text: str, ws=None, device: str | None = None, *, lookup=None, dispatch=None,
                           confirmer=None) -> dict | None:
    """If ``text`` is a scene phrase, run it through ``scene_run`` and return ``{"scene", "text"}`` to speak.

    None when it is not a scene phrase. ``dispatch`` defaults to ``registry.async_dispatch`` (the risk gate)."""
    name = scene_trigger(text, lookup=lookup)
    if name is None:
        return None
    if dispatch is None:
        from hub.tools import registry
        dispatch = registry.async_dispatch
    try:
        raw = await dispatch("scene_run", {"name": name}, ws, device, confirmer=confirmer)
        res = json.loads(raw) if isinstance(raw, str) else raw
    except Exception as e:  # noqa: BLE001 - report, never crash the socket
        log.warning("scene %s failed: %s", name, type(e).__name__)
        return {"scene": name, "text": lines.pick("run.failed", name=name)}
    if not isinstance(res, dict):
        return {"scene": name, "text": lines.pick("run.failed.plain", name=name)}
    say = res.get("summary") or res.get("error") or ("Done." if res.get("ok") else lines.pick("run.failed.plain", name=name))
    return {"scene": name, "text": str(say)[:300]}


# ---------------------------------------------------------------------------------------------------------------
# Handoff phrase (R2-01 H3): "continue on my laptop" offers what the speaking device is showing to the owner's other
# device through the normal ``handoff_to`` dispatch (same gate; the other device must still accept the offer). Whole
# utterance only, and only when the named device is one of the owner's connected devices or a generic word
# ("laptop", "other device"), so "continue on my homework" stays a normal turn.

_HANDOFF = re.compile(r"^(?:continue|carry on|keep going|pick (?:this|that|it) up|move (?:this|that|it))\s+"
                      r"(?:(?:this|that|it)\s+)?(?:on|at|over to|to)\s+(?:my|the|another|other)?\s*(.+)$")
_GENERIC_DEVICE = {"laptop", "desktop", "computer", "pc", "phone", "tablet", "device", "machine", "other device",
                   "other computer", "other laptop", "other machine"}
_APP_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._+-]{0,39}$")


def handoff_trigger(text: str) -> str | None:
    """The device words after "continue on my ..." (e.g. 'laptop', 'other device'), or None."""
    t = normalize(text)
    if not t or len(t.split()) > 8 or len(t) > 70:
        return None
    m = _HANDOFF.match(t)
    if not m:
        return None
    ref = m.group(1).strip()
    if "other" in t.split() and ref in ("device", "computer", "laptop", "machine"):
        ref = "other " + ref
    return ref if ref and len(ref.split()) <= 3 else None


def _target_device(ref: str, origin: str | None, resolve, connected) -> str | None:
    """A connected device id for ``ref``, or None when ``ref`` does not name one of the owner's devices."""
    others = [d for d in connected() if d.get("device_id") != origin and not d.get("is_hub")]
    if not ref.startswith("other "):
        did, _err = resolve(ref)
        if did:
            return did
    if ref in _GENERIC_DEVICE and len(others) == 1:
        return others[0]["device_id"]
    return None


def _app_from_context(ctx: Any) -> str | None:
    proc = str(ctx.get("process") or "") if isinstance(ctx, dict) else ""
    proc = re.sub(r"\.exe$", "", proc.strip(), flags=re.I)
    return proc if proc and _APP_NAME.match(proc) and ".." not in proc else None


async def run_handoff_phrase(text: str, ws=None, device: str | None = None, *, dispatch=None, confirmer=None,
                             resolve=None, connected=None, context=None) -> dict | None:
    """If ``text`` is "continue on my laptop", offer the current app to that device. None when it is not one."""
    ref = handoff_trigger(text)
    if ref is None:
        return None
    try:
        if resolve is None or connected is None or context is None:
            from hub import devices
            resolve = resolve or devices.resolve_device
            connected = connected or devices.list_connected
            context = context or (lambda d: next((x.get("context") for x in devices.list_connected()
                                                  if x.get("device_id") == d), None))
        target = _target_device(ref, device, resolve, connected)
    except Exception:  # noqa: BLE001 - a lookup problem means "not a handoff": fall back to the normal turn
        return None
    if target is None:
        return None
    if target == device:
        return {"handoff": target, "text": lines.pick("handoff.same")}
    try:
        app = _app_from_context(context(device) if device else None)
    except Exception:  # noqa: BLE001
        app = None
    if app is None:
        return {"handoff": target, "text": "I can't tell what you're working on. Give me a link or a file to send."}
    if dispatch is None:
        from hub.tools import registry
        dispatch = registry.async_dispatch
    try:
        raw = await dispatch("handoff_to", {"device": target, "include": [f"app:{app}"]}, ws, device,
                             confirmer=confirmer)
        res = json.loads(raw) if isinstance(raw, str) else raw
    except Exception as e:  # noqa: BLE001 - report, never crash the socket
        log.warning("handoff failed: %s", type(e).__name__)
        return {"handoff": target, "text": "That handoff didn't go through; something broke on my end."}
    if isinstance(res, dict) and res.get("ok"):
        return {"handoff": target, "text": lines.pick("handoff.sent")}
    err = res.get("error") if isinstance(res, dict) else None
    return {"handoff": target, "text": str(err or "That handoff didn't go through.")[:300]}


# ---------------------------------------------------------------------------------------------------------------
# Owner skills (R2-15 K2): an approved skill's trigger phrase runs ``skill__<name>`` through the normal dispatch
# (the same gate, confirmation cards and local-only check as a typed request). Table lookup only, never a model call.

async def run_skill_phrase(text: str, ws=None, device: str | None = None, *, dispatch=None, confirmer=None,
                           manifests: dict | None = None) -> dict | None:
    if not (text or "").strip() or len(text or "") > 160:
        return None
    try:
        from hub.skills import runner as skill_runner
        hit = skill_runner.match_phrase(text, manifests)
    except Exception:  # noqa: BLE001 - skills are optional
        return None
    if hit is None:
        return None
    name, slots = hit
    if dispatch is None:
        from hub.tools import registry
        dispatch = registry.async_dispatch
    try:
        raw = await dispatch(skill_runner.tool_name(name), slots, ws, device, confirmer=confirmer)
        res = json.loads(raw) if isinstance(raw, str) else raw
    except Exception as e:  # noqa: BLE001
        log.warning("skill %s failed: %s", name, type(e).__name__)
        return {"skill": name, "text": lines.pick("run.failed", name=name)}
    if not isinstance(res, dict):
        return {"skill": name, "text": lines.pick("run.failed.plain", name=name)}
    say = res.get("summary") or res.get("error") or ("Done." if res.get("ok") else lines.pick("run.failed.plain", name=name))
    return {"skill": name, "text": str(say)[:300]}


def run_pending_skill_phrase(text: str, *, manifests: dict | None = None, session_id: str | None = None) -> dict | None:
    """The owner asked for a skill that exists but is still pending approval: say so plainly (Settings > Skills) and
    offer the normal way, instead of the model quietly reaching for an unrelated tool. Nothing is approved or run.
    Skipped when ``manifests`` (an explicit active set) is given: that is a test/seam call, not the live store."""
    if manifests is not None:
        return None
    try:
        from hub.skills import runner as skill_runner
        hit = skill_runner.pending_hit(text)
    except Exception:  # noqa: BLE001 - skills are optional
        return None
    if hit is None:
        return None
    ln = lines.say("skill.pending", session_id=session_id, title=hit["title"])
    return {"skill": hit["name"], "pending": True, "text": ln.text, "speech": ln.speech}


async def run_intent_phrase(text: str, ws=None, device: str | None = None, *, dispatch=None, confirmer=None,
                            session_id: str | None = None, now=None, known_app=None, enabled=None,
                            mode: str = "text") -> dict | None:
    """P04b: the built-in command layer (``hub.agent.intents``): "set a timer for ten minutes", "pause the music", "what
    time is it". No model call. A tool intent goes through the SAME registry dispatch and gate as a typed request (never
    a bypass; the table validator guarantees only risk-none, non-always-confirm tools). The trace records
    ``matched_by: intent:<id>`` and the slot values. None when it is not an intent (or the setting is off), so the normal
    turn answers."""
    import time as _time
    if not (text or "").strip() or len(text) > 160:
        return None
    try:
        if enabled is None:
            from hub import settings
            enabled = bool(settings.get("fast_intents_enabled"))
        if not enabled:
            return None
        from hub.agent import intents
        if now is None:
            from hub import clock
            now = clock.get().local_now().replace(tzinfo=None)
        hit = intents.match(text, now, known_app)
    except Exception:  # noqa: BLE001 - a nicety: the model still answers
        return None
    if hit is None:
        return None
    t0 = _time.monotonic()
    ok, say = True, hit.says
    if hit.tool is not None:
        if dispatch is None:
            from hub.tools import registry
            dispatch = registry.async_dispatch
        try:
            raw = await dispatch(hit.tool, dict(hit.args), ws, device, confirmer=confirmer)
            res = json.loads(raw) if isinstance(raw, str) else raw
        except Exception as e:  # noqa: BLE001 - report, never crash the socket
            res = {"ok": False, "error": f"Could not do that: {type(e).__name__}."}
        if not isinstance(res, dict) or res.get("ok") is False:
            ok = False
            err = res.get("error") if isinstance(res, dict) else None
            say = str(err or "Could not do that.")[:300]
        elif hit.tool == "calendar_agenda":
            say = str(res.get("summary") or hit.says)[:400]
    try:
        from hub import trace
        trace.record_fast_path(session_id, hit.matched_by, hit.slots, mode=mode, dur_s=_time.monotonic() - t0,
                               ok=ok, tool=hit.tool)
    except Exception:  # noqa: BLE001 - observability only
        pass
    return {"intent": hit.matched_by, "slots": hit.slots, "text": say}


async def run_phrase(text: str, ws=None, device: str | None = None, *, lookup=None, dispatch=None, confirmer=None,
                     handoff: dict | None = None, skill_manifests: dict | None = None,
                     undo_voice: bool = True, session_id: str | None = None, mode: str = "text") -> dict | None:
    """Every exact spoken trigger, in order: "undo that", scene phrase, "continue on my laptop", owner-skill phrase,
    then the built-in command layer (the owner's own scenes and skills take priority over the built-in table)."""
    out = await run_undo_phrase(text, ws, device, voice=undo_voice, confirmer=confirmer, dispatch=dispatch)
    if out is not None:
        return out
    out = await run_scene_phrase(text, ws, device, lookup=lookup, dispatch=dispatch, confirmer=confirmer)
    if out is not None:
        return out
    out = await run_handoff_phrase(text, ws, device, dispatch=dispatch, confirmer=confirmer, **(handoff or {}))
    if out is not None:
        return out
    out = await run_skill_phrase(text, ws, device, dispatch=dispatch, confirmer=confirmer, manifests=skill_manifests)
    if out is not None:
        return out
    out = run_pending_skill_phrase(text, manifests=skill_manifests)
    if out is not None:
        return out
    return await run_intent_phrase(text, ws, device, dispatch=dispatch, confirmer=confirmer, session_id=session_id,
                                   mode=mode)


# ---------------------------------------------------------------------------------------------------------------
# "Why?" intents (R3-04): why_slow / why_asked / why_failed / which_model / what_did_you_do. The whole utterance must
# be the question; the answer is filled from the previous turn's trace and confirm_log row (see hub.agent.why).

def why_intent(text: str) -> str | None:
    from hub.agent import why
    return why.match(text)


def respond_why(intent: str, trace: dict | None, confirm: dict | None = None) -> dict:
    """Same frame shape as respond(): {"repair": frame, "text": spoken text}. No model."""
    from hub.agent import why
    return {"repair": {"type": "repair", "action": intent}, "text": why.answer(intent, trace, confirm)}


# ---------------------------------------------------------------------------------------------------------------
# Autonomy "why did you do that" and "undo that" (R16). The explainer composes with the per-turn ``why`` above: that one
# reads the previous TURN's trace; this one reads the side-effect journal (what IRIS did on its own) and falls back to
# the last delivered nudge's reasons. Undo runs the inverse through the gate/confirmation as a user-attended call
# (``hub.autonomy.undo``); whole-utterance matching only, like every other phrase here.

_EXPLAIN_PHRASES = frozenset({
    "why did you do that", "why did you just do that", "why did you do that just now", "why did that happen",
    "why did you do that then", "why would you do that", "why did you do it",
})


def explain_intent(text: str) -> bool:
    """True when the WHOLE utterance asks why IRIS did something on its own."""
    from hub.agent import why
    if not text or len(text) > 80:
        return False
    t = why._normalize(text)
    return t in _EXPLAIN_PHRASES


def respond_explain(device: str | None = None, *, lookup=None) -> dict:
    """Same frame shape as respond(). Journal row on this device within 30 minutes, else the last delivered nudge's why,
    else an honest "no record". Deterministic; the spoken text only ever contains allow-listed tokens."""
    try:
        if lookup is None:
            from hub.autonomy import explain
            lookup = explain.explain_recent
        out = lookup(device)
    except Exception:  # noqa: BLE001 - a nicety: never break the turn
        out = None
    text = out["text"] if isinstance(out, dict) and out.get("ok") else "I don't have a record of doing anything on my own recently."
    return {"repair": {"type": "repair", "action": "explain"}, "text": text}


async def run_undo_phrase(text: str, ws=None, device: str | None = None, *, voice: bool = True, confirmer=None,
                          dispatch=None, undo_run=None) -> dict | None:
    """"undo that": the inverse of the last reversible journal row on this device, as a user-attended gated call.
    ``voice`` defaults to True (origin unknown = low taint): anything but notify/desktop asks first. None when the
    utterance is not an undo; "nothing to undo" is answered here, so the static repair answer never fires."""
    intent = match(text)
    if intent is None or intent.action != "undo":
        return None
    try:
        if undo_run is None:
            from hub.autonomy import undo
            undo_run = undo.run
        res = await undo_run(None, ws=ws, device=device, voice=voice, confirmer=confirmer, dispatch=dispatch)
    except Exception as e:  # noqa: BLE001 - report, never crash the socket
        return {"undo": None, "text": "I couldn't undo that; something broke on my end."}
    return {"undo": res.get("journal_id"), "text": str(res.get("text") or lines.pick("undo.none"))[:400]}


# ---------------------------------------------------------------------------------------------------------------
# Memory receipts (R3-07): how_do_you_know / forget_that / thats_outdated, answered from the facts the previous
# answer used (see hub.agent.receipts). ``fast_path`` is the single dispatch the server's repair hook calls.

def receipt_intent(text: str):
    from hub.agent import receipts
    return receipts.match(text)


def respond_receipt(intent: str, pick: int | None, facts: list[dict], archive, delete=None) -> dict | None:
    """Same frame shape as respond(); None means "not mine, take the normal path" (e.g. forget with no facts used)."""
    from hub.agent import receipts
    text = receipts.answer(intent, pick, facts, archive, delete)
    return None if text is None else {"repair": {"type": "repair", "action": intent}, "text": text}


def _default_trace(session_id: str) -> dict | None:
    from hub import memory, trace
    conn = memory._connect()
    try:
        return trace.last_for_session(conn, session_id)
    finally:
        conn.close()


def fast_path(text: str, session_id: str | None, *, trace_lookup=None, confirm_lookup=None,
              facts_lookup=None, archive=None, delete=None, consume=None, device: str | None = None, explain_lookup=None) -> dict | None:
    """Deterministic "why" and receipt answers about the previous turn of ``session_id``; None when ``text`` is
    neither (or has nothing to act on). Never raises: a failed lookup falls back to the normal turn."""
    if not session_id:
        return None
    try:
        if explain_intent(text):
            return respond_explain(device, lookup=explain_lookup)
        why = why_intent(text)
        if why:
            tr = (trace_lookup or _default_trace)(session_id)
            if confirm_lookup is not None:
                cf = confirm_lookup(session_id)
            else:
                from hub import memory
                cf = memory.last_confirmation(session_id)
            return respond_why(why, tr, cf)
        rc = receipt_intent(text)
        if rc:
            from hub import memory
            out = respond_receipt(rc[0], rc[1], (facts_lookup or memory.turn_facts)(session_id),
                                  archive or memory.archive_fact, delete or memory.delete_fact)
            if out is not None and rc[0] != "how_do_you_know" and not out["text"].startswith(("Which one", "I only had")):
                # One action per batch: consume it, so a repeated "forget number 2" (or an ASR re-trigger)
                # cannot re-resolve against the shorter list and hit a different fact.
                (consume or memory.record_turn_facts)(session_id, [])
            return out
    except Exception:  # noqa: BLE001 - a nicety: the normal turn still answers
        import logging
        logging.getLogger("iris.repair").warning("repair fast path failed", exc_info=True)
    return None
