"""Self-check detectors and plan B (autonomy v2 C25, design sections 8.1 and 8.2).

Deterministic, no model, every task turn (when ``selfcheck_enabled``; default OFF):

  tool_error            a failed step with no later recovery (the runner's own ``classify_outcome`` view)
  empty_answer          the final answer is empty or only filler
  capability_refusal    the answer says "no internet / can't access files" while the matching tool group is offered
  unsupported_specific  numbers / proper names in the answer that appear in neither the tool results nor the request
  loop                  the same tool + arguments three or more times in one task
  stall / fallback      ``ModelStalled`` ended the task / the model chain fell back
  user_correction       the NEXT user message is a correction or frustration: labels the PREVIOUS turn

Findings are rows in ``turn_flags`` (table created by ``init_tables``) and a ``thought`` activity event per flag
(``data.selfcheck``), which is how detector counts reach the bus and the Health view (C26). No answer text is stored:
``detail`` is a tool name, a capability group, a model id or a count: never a number or name from the answer.

Recovery (``selfcheck_recovery_enabled``, also default OFF, needs ``selfcheck_enabled``) is ONE attempt per detector per
task, and the unattended case honours the kill switch:
  capability_refusal -> one more round with ONLY the matching tool group offered (the model must use it or say so)
  empty_answer       -> one retry on the next model of the agent chain
  loop               -> the shipped LR-5 note + stop (recorded here as recovered; nothing new runs)
  repeated stall     -> ``struggling()`` for 10 minutes; the lane composes it into its ``stalled`` input so background
                        work pauses, and Health shows "model server struggling"
Nothing here calls a tool by itself, so no gate, grant or journal row is needed: recovery only changes which already
offered tools the model may pick in the next round. Taint, risk gates and approvals are untouched.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Iterable

from hub import clock as hub_clock
from hub import events, memory, settings

log = logging.getLogger("iris.autonomy.selfcheck")

DETECTORS = ("tool_error", "empty_answer", "capability_refusal", "unsupported_specific", "loop", "stall", "fallback",
             "user_correction")
RECOVERABLE = ("capability_refusal", "empty_answer", "loop")
LOOP_MIN = 3
STALL_WINDOW_S = 600.0
STALL_REPEATS = 2
STRUGGLE_S = 600.0
_DETAIL_CAP = 160
_RETENTION_DAYS = 60

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS turn_flags (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,
  session_id TEXT NOT NULL DEFAULT '', turn INTEGER, task_id TEXT NOT NULL DEFAULT '', detector TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '', recovered INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL DEFAULT 'detector')""",
    "CREATE INDEX IF NOT EXISTS idx_turn_flags_ts ON turn_flags(ts)",
    "CREATE INDEX IF NOT EXISTS idx_turn_flags_session ON turn_flags(session_id, turn)",
)


def init_tables(conn: sqlite3.Connection) -> None:
    for stmt in _SCHEMA:
        conn.execute(stmt)


def _conn() -> sqlite3.Connection:
    conn = memory._connect()
    init_tables(conn)
    return conn


@dataclass(frozen=True)
class Flag:
    detector: str
    detail: str = ""


# ------------------------------------------------------------------------------------------------ switches

def enabled() -> bool:
    try:
        return bool(settings.get("selfcheck_enabled"))
    except Exception:  # noqa: BLE001 - unreadable settings: stay passive
        log.exception("selfcheck: settings unreadable; detectors off")
        return False


def recovery_enabled() -> bool:
    try:
        return enabled() and bool(settings.get("selfcheck_recovery_enabled"))
    except Exception:  # noqa: BLE001
        return False


# ------------------------------------------------------------------------------------------------ detectors (pure)

_FILLER = frozenset({"ok", "okay", "done", "sure", "alright", "all right", "got it", "yes", "no", "hmm", "right",
                     "fine", "noted", "yep", "nope", "k"})
_NEG = (r"(?:can'?t|cannot|can\s+not|unable\s+to|not\s+able\s+to|don'?t\s+have|do\s+not\s+have|have\s+no|"
        r"no\s+(?:way|ability)\s+to|no|without|lack|isn'?t\s+connected|not\s+connected|am\s+not\s+able)")
_HAVE_NOT = r"(?:no|without|lack|have\s+no|don'?t\s+have|do\s+not\s+have|isn'?t\s+connected|not\s+connected)"
_VERB = r"(?:access|connect|reach|read|open|browse|search|see|check|look|fetch|get|view|use|touch|query|pull)"
# capability group -> (words that name it in a refusal, tools that serve it)
GROUPS: dict[str, tuple[str, tuple[str, ...]]] = {
    "web": (r"internet|online|real-?time|live\s+(?:data|info|information)|the\s+web|web\s+search",
            ("web_search", "web_fetch")),
    "files": (r"files?|file\s*system|folders?|documents?|local\s+storage|hard\s+drive|your\s+disk",
              ("file_search", "file_read", "file_list")),
    "calendar": (r"calendar|agenda", ("calendar_agenda",)),
    "email": (r"e-?mails?|inbox|gmail", ("email_unread", "email_search")),
    "clipboard": (r"clipboard", ("clipboard_read",)),
}
_GROUP_RE = {g: re.compile(rf"\b{_NEG}\b[^.!?\n]{{0,60}}\b{_VERB}\b[^.!?\n]{{0,60}}\b(?:{words})\b|"
                           rf"\b{_HAVE_NOT}\b[^.!?\n]{{0,25}}\b(?:{words})\b", re.IGNORECASE)
             for g, (words, _t) in GROUPS.items()}
_NUM_TOL = 0.5


def _squash(text: str) -> str:
    return re.sub(r"[\W_]+", "", str(text or "").lower())


def _from_tool_text(answer: str, m: "re.Match", tool_text: str) -> bool:
    """True when the sentence holding the refusal match was lifted from tool / web content (F10): such words are data
    somebody else wrote, not the model's own statement about its abilities."""
    if not tool_text:
        return False
    a = max(answer.rfind(c, 0, m.start()) for c in ".!?\n") + 1
    ends = [i for i in (answer.find(c, m.end()) for c in ".!?\n") if i >= 0]
    sentence = _squash(answer[a:min(ends) if ends else len(answer)])
    window = _squash(answer[m.start():m.end()])
    hay = _squash(tool_text)
    return bool(window) and (window in hay or (len(sentence) >= 12 and sentence in hay))


def refusal_group(answer: str, tool_names: Iterable[str], ran_ok: Iterable[str] = (),
                  tool_text: str = "") -> tuple[str, list[str]] | None:
    """(group, offered tools of that group) when the MODEL'S OWN answer claims it cannot do something an offered tool
    does. A claim that only repeats text found in a tool result (a web page saying "I have no access to your e-mail")
    is ignored (F10)."""
    names, ran = set(tool_names), set(ran_ok)
    text = str(answer or "")
    for group, (_words, tools) in GROUPS.items():
        have = [t for t in tools if t in names]
        if not have or ran & set(tools):
            continue
        for m in _GROUP_RE[group].finditer(text):
            if not _from_tool_text(text, m, tool_text):
                return group, have
    return None


def _tool_text_all(steps: Iterable[Any]) -> str:
    """Every tool result, ok or not: used to tell the model's own words from words copied out of tool output."""
    return "\n".join(str(getattr(s, "result", "") or "") for s in steps)


def _tool_text(steps: Iterable[Any]) -> str:
    return "\n".join(str(getattr(s, "result", "") or "") for s in steps if getattr(s, "ok", False))


def _unsupported(answer: str, goal: str, steps: list[Any], history_text: str) -> list[str]:
    from hub.agent import speech
    support = _tool_text(steps)
    if not support.strip():
        return []        # nothing to compare against: this is chit-chat, not a grounded answer
    known = speech.numbers_in(support + "\n" + goal + "\n" + history_text)
    known_names = speech._names_in(support + "\n" + goal + "\n" + history_text)
    bad: list[str] = []
    for n in speech.numbers_in(answer):
        if abs(n) < 10 and float(n).is_integer():
            continue     # "two files", "3 results" are counting, not a claim worth flagging
        if not any(abs(n - k) <= max(_NUM_TOL, abs(k) * 0.01) for k in known):
            bad.append(("%g" % n))
    for nm in sorted(speech._names_in(answer) - known_names):
        bad.append(nm)
    return bad[:5]


def detect(*, goal: str, answer: str, steps: list[Any], outcome: str, stop_reason: str | None = None,
           model_error: str | None = None, tool_names: Iterable[str] = (), fell_back_from: str | None = None,
           history_text: str = "", repeat_stop: bool = False) -> list[Flag]:
    """Pure: every detector that fires for one finished task."""
    flags: list[Flag] = []
    ans = str(answer or "")
    if outcome in ("partial", "failed") and not model_error and any(
            not getattr(s, "ok", True) and not getattr(s, "declined", False) for s in steps):
        failed = [s for s in steps if not getattr(s, "ok", True) and not getattr(s, "declined", False)]
        flags.append(Flag("tool_error", getattr(failed[-1], "tool", "")))
    if not model_error and (not ans.strip() or re.sub(r"[\W_]+", " ", ans).strip().lower() in _FILLER):
        flags.append(Flag("empty_answer"))
    if ans and not model_error:
        ran_ok = {getattr(s, "tool", "") for s in steps if getattr(s, "ok", False)}
        grp = refusal_group(ans, tool_names, ran_ok, _tool_text_all(steps))
        if grp:
            flags.append(Flag("capability_refusal", grp[0]))
        bad = _unsupported(ans, goal, steps, history_text) if outcome != "failed" else []
        if bad:
            flags.append(Flag("unsupported_specific", f"count={len(bad)}"))      # F10: a count, never the names / numbers
    sigs: dict[str, int] = {}
    for s in steps:
        key = str(getattr(s, "tool", "")) + json.dumps(getattr(s, "args", {}), sort_keys=True, default=str)
        sigs[key] = sigs.get(key, 0) + 1
    looped = [k for k, n in sigs.items() if n >= LOOP_MIN]
    if looped or repeat_stop:
        name = (looped[0] if looped else (getattr(steps[-1], "tool", "") if steps else ""))
        flags.append(Flag("loop", name.split("{", 1)[0][:60]))
    if stop_reason == "model_stalled":
        flags.append(Flag("stall"))
    if fell_back_from:
        flags.append(Flag("fallback", str(fell_back_from)[:80]))
    return flags


_CORRECTION = re.compile(
    r"^\s*(?:no[,.!]?\s+|nope[,.!]?\s+|wait[,.!]?\s+)?(?:that(?:'s|\s+is|\s+was)\s+(?:wrong|incorrect|not\s+right|not\s+correct|"
    r"not\s+what\s+i)|you(?:'re|\s+are)\s+wrong|(?:that|this)\s+(?:isn'?t|is\s+not)\s+(?:right|what\s+i)|not\s+what\s+i\s+"
    r"(?:asked|meant|said|wanted)|why\s+did\s+you\s+(?:do|say)\s+that|i\s+(?:just\s+)?(?:said|asked\s+for|told\s+you)\b|"
    r"(?:ugh|come\s+on|seriously)[,.!? ]|you\s+(?:keep|still)\s+(?:getting|doing|saying)|that\s+did(?:n'?t|\s+not)\s+work)",
    re.IGNORECASE)


def is_correction(text: str) -> bool:
    """A correction / frustration message. Pure; also true for the shipped corrections module's phrases."""
    t = " ".join(str(text or "").split())
    if not t or len(t) > 300:
        return False
    if _CORRECTION.match(t):
        return True
    try:
        from hub.agent import corrections
        return corrections.detect(t, None) is not None
    except Exception:  # noqa: BLE001 - the phrase list above stands alone
        return False


# ------------------------------------------------------------------------------------------------ store

def _ts() -> str:
    return hub_clock.get().now().isoformat()


def record(session_id: str | None, task_id: str, flags: Iterable[Flag], *, turn: int | None = None,
           recovered: Iterable[str] = (), source: str = "detector") -> list[int]:
    """Write one ``turn_flags`` row per flag and one bus event per flag. Never raises."""
    rec = set(recovered)
    ids: list[int] = []
    rows = [f for f in flags if f.detector in DETECTORS]
    if not rows:
        return ids
    try:
        conn = _conn()
        try:
            for f in rows:
                cur = conn.execute(
                    "INSERT INTO turn_flags (ts, session_id, turn, task_id, detector, detail, recovered, source) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (_ts(), session_id or "", turn, task_id or "", f.detector, str(f.detail or "")[:_DETAIL_CAP],
                     1 if f.detector in rec else 0, source))
                ids.append(int(cur.lastrowid))
            conn.execute("DELETE FROM turn_flags WHERE ts < ?",
                         ((hub_clock.get().now() - timedelta(days=_RETENTION_DAYS)).isoformat(),))
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error:
        log.exception("selfcheck: could not write turn_flags")
        return ids
    for f in rows:
        try:
            events.emit_activity("thought", f"Self-check: {f.detector}", task_id=task_id or None,
                                 data={"selfcheck": {"detector": f.detector, "recovered": f.detector in rec,
                                                     "source": source}})
        except Exception:  # noqa: BLE001 - observability only
            log.debug("selfcheck event skipped", exc_info=True)
    return ids


def note_user_text(session_id: str | None, turn: int | None, text: str) -> bool:
    """A new user message: when it is a correction, label the PREVIOUS turn of this session ``user_correction``
    (once per turn). Returns True when a label was written. Off unless ``selfcheck_enabled``."""
    if not enabled() or not session_id or not turn or turn < 2 or not is_correction(text):
        return False
    prev = turn - 1
    try:
        conn = _conn()
        try:
            if conn.execute("SELECT 1 FROM turn_flags WHERE session_id=? AND turn=? AND detector='user_correction'",
                            (session_id, prev)).fetchone():
                return False
        finally:
            conn.close()
    except sqlite3.Error:
        log.exception("selfcheck: correction lookup failed")
        return False
    return bool(record(session_id, "", [Flag("user_correction")], turn=prev, source="label"))


def counts(days: int = 7) -> dict[str, dict[str, int]]:
    """{detector: {"flagged": n, "recovered": n}} over the last ``days``."""
    since = (hub_clock.get().now() - timedelta(days=max(1, int(days)))).isoformat()
    out: dict[str, dict[str, int]] = {d: {"flagged": 0, "recovered": 0} for d in DETECTORS}
    try:
        conn = _conn()
        try:
            for r in conn.execute("SELECT detector, COUNT(*) n, COALESCE(SUM(recovered),0) r FROM turn_flags "
                                  "WHERE ts >= ? GROUP BY detector", (since,)):
                if r["detector"] in out:
                    out[r["detector"]] = {"flagged": int(r["n"]), "recovered": int(r["r"])}
        finally:
            conn.close()
    except sqlite3.Error:
        log.exception("selfcheck: counts failed")
    return out


def recent(limit: int = 50, detector: str | None = None) -> list[dict]:
    try:
        conn = _conn()
        try:
            q, a = "SELECT * FROM turn_flags", []
            if detector:
                q, a = q + " WHERE detector=?", [detector]
            rows = conn.execute(q + " ORDER BY id DESC LIMIT ?", (*a, max(1, min(int(limit), 500)))).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()
    except sqlite3.Error:
        log.exception("selfcheck: recent failed")
        return []


# ------------------------------------------------------------------------------------------------ stall tracking

_stalls: list[float] = []


def reset_for_tests() -> None:
    _stalls.clear()


def note_stall() -> None:
    now = hub_clock.get().monotonic()
    _stalls.append(now)
    del _stalls[:-20]


def struggling() -> bool:
    """True for ``STRUGGLE_S`` after ``STALL_REPEATS`` stalls inside ``STALL_WINDOW_S`` (and recovery is enabled)."""
    if not recovery_enabled():
        return False
    now = hub_clock.get().monotonic()
    recent_ = [t for t in _stalls if now - t <= STALL_WINDOW_S]
    if len(recent_) < STALL_REPEATS:
        return False
    return now - max(recent_) <= STRUGGLE_S


# ------------------------------------------------------------------------------------------------ per-task watch

@dataclass
class TaskWatch:
    """What the runner needs from this module for one task: switches read once, one-attempt bookkeeping."""
    on: bool = False
    recover: bool = False
    used: set = field(default_factory=set)

    @classmethod
    def for_task(cls, *, unattended: bool = False) -> "TaskWatch":
        on = enabled()
        rec = on and recovery_enabled()
        if rec and unattended:
            try:
                from hub.autonomy import killswitch
                if killswitch.is_paused():
                    rec = False       # paused autonomy: unattended work takes no extra attempt
            except Exception:  # noqa: BLE001 - cannot tell: no extra attempt
                rec = False
        return cls(on=on, recover=rec)

    def may(self, detector: str) -> bool:
        return self.recover and detector in RECOVERABLE and detector not in self.used

    def take(self, detector: str) -> bool:
        """Claim the single attempt for ``detector``; False when already spent or recovery is off."""
        if not self.may(detector):
            return False
        self.used.add(detector)
        return True

    def refusal(self, answer: str, tool_names: Iterable[str], ran_ok: Iterable[str],
                tool_text: str = "") -> tuple[str, list[str]] | None:
        if not self.may("capability_refusal"):
            return None
        grp = refusal_group(answer, tool_names, ran_ok, tool_text)
        if grp and self.take("capability_refusal"):
            return grp
        return None

    def finish(self, *, session_id: str | None, task_id: str, turn: int | None, goal: str, answer: str,
               steps: list[Any], outcome: str, stop_reason: str | None, model_error: str | None,
               tool_names: Iterable[str], fell_back_from: str | None, history_text: str = "") -> list[Flag]:
        """Detect + record. Never raises (a self-check bug must not change what the user gets)."""
        if not self.on:
            return []
        try:
            flags = detect(goal=goal, answer=answer, steps=steps, outcome=outcome, stop_reason=stop_reason,
                           model_error=model_error, tool_names=tool_names, fell_back_from=fell_back_from,
                           history_text=history_text, repeat_stop=stop_reason == "repeat")
            if any(f.detector == "stall" for f in flags):
                note_stall()
            recovered = set(self.used)
            if any(f.detector == "loop" for f in flags) and stop_reason == "repeat":
                recovered.add("loop")       # the shipped LR-5 note + stop already acted
            record(session_id, task_id, flags, turn=turn, recovered=recovered)
            return flags
        except Exception:  # noqa: BLE001
            log.exception("selfcheck: finish failed")
            return []


def tool_defs(tools: list[dict], names: Iterable[str]) -> list[dict]:
    """The offered tool definitions restricted to ``names`` (the forced round of a capability recovery)."""
    want = set(names)
    return [t for t in tools if t.get("function", {}).get("name") in want]


def recovery_note(group: str, names: Iterable[str]) -> str:
    return ("You said you can't do that, but you can: " + ", ".join(sorted(names)) + " "
            f"({group}) is available right now. Call it for boss's request. If it truly returns nothing useful, "
            "say what it returned instead of claiming you have no access.")


# ------------------------------------------------------------------------------------------------ component

def _install(rt: Any) -> None:
    """Compose ``struggling()`` into the lane's stalled input so background work pauses while the model server is
    struggling (design 8.2). Fails safe: when the lane has no inputs object nothing is wrapped."""
    lane = getattr(rt, "lane", None)
    inputs = getattr(lane, "inputs", None)
    if inputs is None or getattr(rt, "_selfcheck_orig", None) is not None:
        return
    orig = inputs.stalled
    rt._selfcheck_orig = orig
    inputs.stalled = lambda: bool(orig()) or struggling()


def _uninstall(rt: Any) -> None:
    orig = getattr(rt, "_selfcheck_orig", None)
    if orig is not None:
        rt.lane.inputs.stalled = orig
        rt._selfcheck_orig = None
    _stalls.clear()


COMPONENT = {"name": "selfcheck", "init_tables": init_tables, "start": _install, "stop": _uninstall}
