"""R3-04 "Why?" explainer: answer the owner's questions about his own LAST turn from its trace. Pure and deterministic:
no model, no I/O, no network. Templates are filled only with numbers and names that are in the trace; when a span or a
duration is missing we say so ("I don't have timing for that part") and never infer blame.

Trace shape is ``hub.trace`` rows: ``{served_by, outcome, total_ms, spans: [{name, dur_ms, attrs}]}``. Span names read:
``model_swap`` (attrs: model), ``tool`` (attrs: tool, ok, error), ``fallback`` (attrs: source = model that failed,
model = model used). ``confirm`` is the last confirm_log resolution for the turn: ``{tool, reason, taint_source}``.
Names that reach speech are matched against a strict allow-pattern, because span attrs can carry tool/web-derived text.
"""
from __future__ import annotations

import re

from hub.persona import lines

INTENTS = ("why_slow", "why_asked", "why_failed", "which_model", "what_did_you_do")

_MAX_CHARS = 60
_MAX_WORDS = 9
_FILLER = re.compile(r"^(?:(?:hey|ok|okay|um|uh|well|so)\s+)*(?:iris\s+)?(?:please\s+)?")
_PATTERNS: tuple[tuple[str, re.Pattern], ...] = tuple((n, re.compile(p)) for n, p in (
    ("why_slow", r"(?:why|how come) (?:was|is|did|does) (?:that|it|this) (?:take )?(?:so |too |that )?"
                 r"(?:slow|long|forever|\d{1,4} seconds?)(?: to (?:answer|respond|reply))?"
                 r"|why (?:so|too) slow|what took (?:so )?long"
                 r"|(?:that|it) took (?:so long|forever|a long time|\d{1,4} seconds?)(?: why)?"),
    ("why_asked", r"why (?:did you|are you|do you|would you) (?:ask|asking|need)(?: me)?"
                  r"(?: to confirm| for confirmation| (?:for )?my (?:ok|okay|permission|approval))?"
                  r"|why do i have to (?:confirm|approve)(?: that| it)?|why the confirmation"),
    ("why_failed", r"why (?:did|does|is) (?:that|it|this) (?:fail|not work|break|go wrong)"
                   r"|why (?:didnt|doesnt|isnt|wasnt) (?:that|it|this) (?:work|working)"
                   r"|what went wrong|why did you fail|why (?:couldnt|cant) you do that"),
    ("which_model", r"(?:which|what) model (?:answered|was that|was it|did you use|is this|are you using"
                    r"|did that|just answered)|who answered that"),
    ("what_did_you_do", r"what (?:did|have) you (?:just )?(?:do|done|run|use|used)(?: there| just now)?"
                        r"|what tools? did you (?:just )?use"),
))


def _normalize(text: str) -> str:
    t = text.lower().replace("’", "'")
    t = re.sub(r"[^a-z0-9' ]+", " ", t).replace("'", "")
    t = re.sub(r"\s+", " ", t).strip()
    for _ in range(2):
        t = _FILLER.sub("", t).strip()
    return t


def match(text: str | None) -> str | None:
    """The why-intent name for a WHOLE-utterance question, else None. Length-capped before any regex work."""
    if not text or len(text) > _MAX_CHARS + 24:  # room for "hey iris, please" filler
        return None
    t = _normalize(text)
    if not t or len(t) > _MAX_CHARS or len(t.split()) > _MAX_WORDS:
        return None
    for name, pat in _PATTERNS:
        if pat.fullmatch(t):
            return name
    return None


# ------------------------------------------------------------------------------------------------ answers
_SAFE_NAME = re.compile(r"[A-Za-z0-9_.:/-]{1,40}")
_SAFE_SRC = re.compile(r"[a-z_]{1,20}")
_SIGNIFICANT_MS = 1000
_EXPLAINED_MIN = 0.6
_NO_TIMING = "I don't have timing for that part."
_NO_RECORD = "I don't have a record of that turn."
_TAINT_SRC = {"email": "an email", "web": "a web page", "page": "a web page", "file": "a file",
              "message": "a message", "document": "a document"}


def _name(v) -> str | None:
    return v if isinstance(v, str) and _SAFE_NAME.fullmatch(v) else None


def _secs(ms) -> str:
    n = ms / 1000
    s = str(round(n)) if n >= 10 else f"{n:.1f}".rstrip("0").rstrip(".")
    return f"{s} s"


def _dur(span: dict) -> int | float | None:
    d = span.get("dur_ms")
    return d if isinstance(d, (int, float)) and not isinstance(d, bool) and d >= 0 else None


def _spans(trace) -> list[dict]:
    sp = trace.get("spans") if isinstance(trace, dict) else None
    return [s for s in sp if isinstance(s, dict)] if isinstance(sp, list) else []


def _attrs(span: dict) -> dict:
    a = span.get("attrs")
    return a if isinstance(a, dict) else {}


def _tool_phrase(span: dict) -> str:
    t = _name(_attrs(span).get("tool"))
    return f"the {t} call" if t else "a tool call"


def _cap(s: str) -> str:
    return s[0].upper() + s[1:]


def _why_slow(trace: dict) -> str:
    parts: list[str] = []
    explained = 0
    for s in _spans(trace):
        d = _dur(s)
        if d is None or d < _SIGNIFICANT_MS or s.get("name") not in ("model_swap", "tool"):
            continue
        explained += d
        if s["name"] == "model_swap":
            m = _name(_attrs(s).get("model"))
            parts.append(f"I had to load {m} ({_secs(d)})" if m else f"I had to load a model ({_secs(d)})")
        else:
            parts.append(f"{_tool_phrase(s)} took {_secs(d)}")
    if not parts:
        return _NO_TIMING
    text = _cap(parts[0] + "".join(f", then {p}" for p in parts[1:3])) + "."
    total = trace.get("total_ms")
    if isinstance(total, (int, float)) and total > 0 and explained < _EXPLAINED_MIN * total:
        text += " I don't have timing for the rest."
    return text


def _why_failed(trace: dict) -> str:
    if trace.get("outcome") not in ("failed", "partial", "timed_out", "declined"):
        return lines.pick("why.not_failed")
    for s in _spans(trace):
        a = _attrs(s)
        if s.get("name") == "tool" and a.get("ok") is False:
            t = _cap(_tool_phrase(s))
            if a.get("error") == "timeout":
                d = _dur(s)
                after = f" after {_secs(d)}" if d is not None else ""
                return f"{t} timed out{after}, so I could not finish."
            return f"{t} failed, so I could not finish."
    return "I don't have details for that part."


def _which_model(trace: dict) -> str:
    served = _name(trace.get("served_by"))
    if not served:
        return "I don't have a record of which model answered."
    for s in _spans(trace):
        if s.get("name") == "fallback":
            src = _name(_attrs(s).get("source"))
            if src:
                return f"I answered with {served}, after {src} failed."
    return f"I answered with {served}."


def _why_asked(confirm: dict | None) -> str:
    if not isinstance(confirm, dict):
        return "I did not ask you to confirm anything on that turn."
    if confirm.get("reason") == "tainted":
        src = confirm.get("taint_source")
        what = _TAINT_SRC.get(src) if isinstance(src, str) and _SAFE_SRC.fullmatch(src) else None
        return (f"Because I'd just read {what or 'something from outside'}, "
                "so anything that writes needs your OK for the next half hour.")
    t = _name(confirm.get("tool"))
    return lines.pick("why.asked", tool=_cap(t or "that action"))


def _what_did_you_do(trace: dict) -> str:
    tools = [_name(_attrs(s).get("tool")) or "a tool" for s in _spans(trace) if s.get("name") == "tool"]
    if not tools:
        return "I answered directly, without using any tools."
    return "I used " + ", then ".join(tools[:5]) + "."


def answer(intent: str, trace: dict | None, confirm: dict | None = None) -> str:
    """The spoken answer for ``intent`` about the previous turn's ``trace``. Never raises, never infers."""
    if intent == "why_asked":
        return _why_asked(confirm) if (isinstance(trace, dict) or confirm) else _NO_RECORD
    if not isinstance(trace, dict):
        return _NO_RECORD
    try:
        if intent == "why_slow":
            return _why_slow(trace)
        if intent == "why_failed":
            return _why_failed(trace)
        if intent == "which_model":
            return _which_model(trace)
        if intent == "what_did_you_do":
            return _what_did_you_do(trace)
    except Exception:  # noqa: BLE001 - an explainer must never break a turn
        return _NO_TIMING
    return _NO_RECORD
