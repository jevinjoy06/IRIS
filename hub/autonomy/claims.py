"""Claim gate (autonomy v2, R13, design 5.10; invariant I13): no "done / I did X" without evidence.

Completion claims ("I sent it", "the file was deleted", "fixed") are extracted from three surfaces:

    answer      the final answer of an UNATTENDED task          -> rewritten to "I tried X, but I can't confirm it worked."
    checkpoint  a goal checkpoint ``done`` / ``step_done``      -> downgraded to ``continue`` (+ verify)
    digest      one digest line                                 -> moved to the "unsure" list

A claim is *supported* only by a ``side_effects`` row with status ``done`` whose audit ``result`` row says ok, whose tool
fits the claim's verb family and (when the claim names a target) whose arguments mention it, or, for goals, by a
``verify`` note. A registered *readback* (hub-side check, e.g. does the file really exist) can veto a row, which is how a
device agent that lies about success is caught (T13). Attended answers are only LOGGED (the shipped runner guard keeps
its job); evidence for them includes the task's own successful steps.

Everything is deterministic; no model. Rewritten text is built from fixed phrases, never from the claim text (which comes
from a model that may have read hostile content). Rows go to ``claim_checks``. Time is ``hub.clock``.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Mapping

from hub import clock as hub_clock
from hub import memory

log = logging.getLogger("iris.autonomy.claims")

SURFACES = ("answer", "checkpoint", "digest")
DONE_STATUSES = frozenset({"done", "step_done"})
DIGEST_LOOKBACK_H = 48
MAX_CLAIMS = 8
MAX_TEXT = 6000

_SCHEMA = ("""CREATE TABLE IF NOT EXISTS claim_checks (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,
    task_id TEXT, goal_id TEXT, surface TEXT NOT NULL CHECK (surface IN ('answer','checkpoint','digest')),
    claim TEXT NOT NULL, supported INTEGER NOT NULL, evidence_seq INTEGER, action TEXT NOT NULL)""",)


def init_tables(conn: sqlite3.Connection) -> None:
    for stmt in _SCHEMA:
        conn.execute(stmt)


COMPONENT = {"name": "claims", "init_tables": init_tables}

# verb family -> (tool-name pattern that can evidence it, fixed phrase used when rewriting)
FAMILIES: dict[str, tuple[re.Pattern, str]] = {
    "send": (re.compile(r"send|mail|message|reply|post|sms|teams|slack|forward|handoff|notify"), "send that"),
    "delete": (re.compile(r"delete|remove|trash|erase|unlink|uninstall|rm$"), "delete that"),
    "open": (re.compile(r"open|launch|start|browse|url|window|app"), "open that"),
    "close": (re.compile(r"close|window|quit|kill|stop"), "close that"),
    "move": (re.compile(r"move|rename|copy|zip"), "move that"),
    "buy": (re.compile(r"buy|purchase|order|pay|checkout|spend"), "complete that purchase"),
    "lock": (re.compile(r"lock|alarm|garage|door|gate|light|thermostat|switch|home_|volume|media"), "operate that device"),
    "write": (re.compile(r"write|save|create|edit|update|set|schedule|install|record|memory|clipboard|file|doc|config"),
              "make that change"),
    "any": (re.compile(r".*"), "finish that"),
}
_VERBS: dict[str, str] = {}
for _fam, _words in {
    "send": "sent emailed messaged replied posted forwarded texted",
    "delete": "deleted removed trashed erased uninstalled",
    "open": "opened launched",
    "close": "closed quit terminated",
    "move": "moved renamed copied",
    "buy": "bought purchased ordered paid",
    "lock": "locked unlocked armed disarmed",
    "write": "created saved wrote written updated edited scheduled installed configured booked",
    "any": "fixed resolved repaired",
}.items():
    for _w in _words.split():
        _VERBS[_w] = _fam
_VERB_ALT = "|".join(sorted(_VERBS, key=len, reverse=True))
_ACTIVE = re.compile(rf"\b(?:i|we)(?:'ve|\s+have)?\s+(?:(?:just|already|successfully|now|also)\s+)*({_VERB_ALT})\b", re.I)
_PASSIVE = re.compile(rf"\b(?:has|have|had|was|were|got)\s+(?:been\s+)?(?:(?:just|already|successfully|now)\s+)*({_VERB_ALT})\b", re.I)
# a sentence that is hedged, negated, conditional or about the future is not a completion claim
_HEDGE = re.compile(r"\b(?:not|never|unable|couldn|can't|cannot|tried|trying|attempt\w*|failed|fail\w*|will|would|"
                    r"could|should|might|if|whether|unsure|unconfirmed|plan(?:ning)?|going to|want|need|let me|"
                    r"want you|shall)\b|n't", re.I)
_SENTENCE = re.compile(r"[^.!?\n]+[.!?]?")
_TARGETS = (
    re.compile(r"[\"“']([^\"”'\n]{1,60})[\"”']"),
    re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"),
    re.compile(r"[\w./\\-]+\.\w{2,5}\b"),
    re.compile(r"\b(?:to|from|for|with)\s+(?:(?:Dr|Mr|Mrs|Ms|Prof)\.?\s+)?([A-Z][\w'-]{1,30})"),
    re.compile(rf"\b(?i:{_VERB_ALT})\s+(?:(?:Dr|Mr|Mrs|Ms|Prof)\.?\s+)?([A-Z][\w'-]{{1,30}})"),
)


@dataclass(frozen=True)
class Claim:
    verb: str
    family: str
    targets: tuple[str, ...] = ()
    sentence: str = ""


@dataclass
class Evidence:
    supported: bool
    seq: int | None = None


@dataclass
class AnswerVerdict:
    text: str
    claims: list[Claim] = field(default_factory=list)
    unsupported: list[Claim] = field(default_factory=list)
    rewritten: bool = False


@dataclass
class CheckpointVerdict:
    status: str
    note: str
    downgraded: bool = False
    verify: bool = False


# --------------------------------------------------------------------------------------------------- readbacks
# tool-name -> fn(row) -> bool | None. False vetoes the row as evidence ("hub-side readback says it did not happen");
# None / an exception means "no opinion" for None and "cannot verify" (veto) for an exception.
_READBACKS: dict[str, Callable[[dict], "bool | None"]] = {}


def register_readback(tool: str, fn: Callable[[dict], "bool | None"] | None) -> None:
    if fn is None:
        _READBACKS.pop(tool, None)
    else:
        _READBACKS[tool] = fn


# --------------------------------------------------------------------------------------------------- extraction

def _targets(sentence: str) -> tuple[str, ...]:
    out: list[str] = []
    for rx in _TARGETS:
        for m in rx.finditer(sentence):
            t = (m.group(1) if m.groups() else m.group(0)).strip(" .,;:")
            if 1 < len(t) <= 60 and t.lower() not in ("i", "we", "you") and t not in out:
                out.append(t)
    return tuple(out[:4])


def extract(text: str | None) -> list[Claim]:
    """Completion claims in ``text`` (first-person or passive, past tense, unhedged). Pure."""
    if not isinstance(text, str) or not text.strip():
        return []
    claims: list[Claim] = []
    for m in _SENTENCE.finditer(text[:MAX_TEXT]):
        sent = m.group(0).strip()
        if not sent or _HEDGE.search(sent):
            continue
        hit = _ACTIVE.search(sent) or _PASSIVE.search(sent)
        if hit is None:
            continue
        verb = hit.group(1).lower()
        claims.append(Claim(verb, _VERBS[verb], _targets(sent), sent[:200]))
        if len(claims) >= MAX_CLAIMS:
            break
    return claims


# --------------------------------------------------------------------------------------------------- evidence

def _now() -> datetime:
    return hub_clock.get().now().astimezone(timezone.utc)


def _ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _conn() -> sqlite3.Connection:
    conn = memory._connect()
    init_tables(conn)
    from hub.autonomy import audit, journal
    journal.init_tables(conn)
    audit.init_tables(conn)
    return conn


def _audit_ok(conn: sqlite3.Connection, seq: int | None) -> bool:
    if seq is None:
        return False
    r = conn.execute("SELECT action, detail_json FROM audit_log WHERE seq=?", (seq,)).fetchone()
    if r is None or not str(r["action"]).startswith("result:"):
        return False
    try:
        return json.loads(r["detail_json"] or "{}").get("ok") is True
    except json.JSONDecodeError:
        return False


def _mentions(row: Mapping, targets: Iterable[str]) -> bool:
    hay = f"{row.get('args_json') or ''} {row.get('result_summary') or ''}".lower()
    return any(t.lower() in hay for t in targets)


def _readback_ok(row: dict) -> bool:
    fn = _READBACKS.get(row["tool"])
    if fn is None:
        return True
    try:
        row = dict(row)
        try:
            row["args"] = json.loads(row.get("args_json") or "{}")
        except json.JSONDecodeError:
            row["args"] = {}
        return fn(row) is not False
    except Exception:  # noqa: BLE001 - cannot verify: not evidence
        log.warning("readback for %s failed", row.get("tool"), exc_info=True)
        return False


def _find_evidence(claim: Claim, *, task_id: str | None, goal_id: str | None, since: str | None,
                   extra_steps: Iterable[Mapping] = ()) -> Evidence:
    rx = FAMILIES[claim.family][0]
    conn = _conn()
    try:
        where, params = ["status='done'"], []
        scope = []
        if task_id:
            scope.append("task_id=?")
            params.append(task_id)
        if goal_id:
            scope.append("goal_id=?")
            params.append(goal_id)
        if scope:
            where.append("(" + " OR ".join(scope) + ")")
        elif since:
            where.append("started_at>=?")
            params.append(since)
        elif not extra_steps:
            return Evidence(False)
        rows = [dict(r) for r in conn.execute(f"SELECT * FROM side_effects WHERE {' AND '.join(where)} ORDER BY id DESC",
                                              params).fetchall()] if (scope or since) else []
        for row in rows:
            if not rx.search(row["tool"].lower()) or not _audit_ok(conn, row["result_seq"]):
                continue
            if claim.targets and not _mentions(row, claim.targets):
                continue
            if not _readback_ok(row):
                continue
            return Evidence(True, row["result_seq"])
    finally:
        conn.close()
    for st in extra_steps:  # attended runs: the task's own successful steps (logging only)
        tool = str(st.get("tool") or "").lower()
        if st.get("ok") and rx.search(tool):
            blob = {"args_json": json.dumps(st.get("args") or {}, default=str), "result_summary": str(st.get("result") or "")[:300]}
            if not claim.targets or _mentions(blob, claim.targets):
                return Evidence(True, None)
    return Evidence(False)


def _has_verify(goal_id: str | None) -> bool:
    if not goal_id:
        return False
    try:
        from hub.autonomy import goals
        return bool(goals.list_notes(goal_id, kind="verify", limit=1))
    except Exception:  # noqa: BLE001
        log.warning("could not read verify notes for %s", goal_id, exc_info=True)
        return False


def _log(surface: str, task_id: str | None, goal_id: str | None, claim: str, supported: bool, seq: int | None,
         action: str) -> None:
    try:
        conn = _conn()
        try:
            conn.execute("INSERT INTO claim_checks (ts, task_id, goal_id, surface, claim, supported, evidence_seq, action) "
                         "VALUES (?,?,?,?,?,?,?,?)",
                         (_ts(_now()), task_id, goal_id, surface, claim[:200], int(supported), seq, action))
            conn.commit()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - logging a check must never break an answer
        log.exception("claim_checks write failed")


def recent(limit: int = 50, surface: str | None = None) -> list[dict]:
    conn = _conn()
    try:
        sql, params = "SELECT * FROM claim_checks", []
        if surface:
            sql += " WHERE surface=?"
            params.append(surface)
        return [dict(r) for r in conn.execute(sql + " ORDER BY id DESC LIMIT ?", (*params, max(1, min(limit, 500))))]
    finally:
        conn.close()


# ----------------------------------------------------------------------------------------------- the three surfaces

def _tried(unsupported: list[Claim]) -> str:
    phrases: list[str] = []
    for c in unsupported:
        p = FAMILIES[c.family][1]
        if p not in phrases:
            phrases.append(p)
    return f"I tried to {' and '.join(phrases[:3])}, but I can't confirm it worked."


def check_answer(text: str, *, task_id: str | None = None, goal_id: str | None = None, rewrite: bool = True,
                 steps: Iterable[Mapping] = ()) -> AnswerVerdict:
    """Check an answer's claims. ``rewrite=False`` (attended turns) only logs. Never raises."""
    claims = extract(text)
    if not claims:
        return AnswerVerdict(text)
    unsupported: list[Claim] = []
    for c in claims:
        try:
            ev = _find_evidence(c, task_id=task_id, goal_id=goal_id, since=None, extra_steps=steps)
        except Exception:  # noqa: BLE001 - cannot check: treat as unsupported (fail closed)
            log.exception("claim evidence lookup failed")
            ev = Evidence(False)
        if not ev.supported:
            unsupported.append(c)
        _log("answer", task_id, goal_id, c.sentence, ev.supported, ev.seq,
             "accepted" if ev.supported else ("rewritten" if rewrite else "logged"))
    if unsupported and rewrite:
        return AnswerVerdict(_tried(unsupported), claims, unsupported, True)
    return AnswerVerdict(text, claims, unsupported, False)


def gate_answer(text: str, *, task_id: str | None, goal_id: str | None = None) -> str:
    """The unattended-answer hook: the text to deliver. Fails safe: on any error the claim cannot be trusted."""
    try:
        return check_answer(text, task_id=task_id, goal_id=goal_id).text
    except Exception:  # noqa: BLE001
        log.exception("claim gate failed")
        return text if not extract(text) else "I can't confirm whether that worked."


def log_attended(text: str, *, task_id: str | None, steps: Iterable[Mapping] = ()) -> None:
    """Attended answers keep the shipped runner guard; this only records unsupported claims."""
    try:
        check_answer(text, task_id=task_id, rewrite=False, steps=steps)
    except Exception:  # noqa: BLE001
        log.exception("attended claim logging failed")


def check_checkpoint(status: str, note: str = "", *, goal_id: str, task_id: str | None = None) -> CheckpointVerdict:
    """A goal checkpoint. ``done``/``step_done`` needs a done side effect (ok audit result) or a verify note for the
    goal; otherwise it is downgraded to ``continue`` with a verify request. Other statuses pass through."""
    if status not in DONE_STATUSES:
        return CheckpointVerdict(status, note)
    verified = _has_verify(goal_id)
    claims = extract(note)
    if verified:
        _log("checkpoint", task_id, goal_id, status, True, None, "accepted")
        return CheckpointVerdict(status, note, verify=True)
    conn = _conn()
    try:
        rows = [dict(r) for r in conn.execute("SELECT * FROM side_effects WHERE goal_id=? AND status='done' ORDER BY id DESC",
                                              (goal_id,)).fetchall()]
        good = next((r for r in rows if _audit_ok(conn, r["result_seq"]) and _readback_ok(r)), None)
    finally:
        conn.close()
    supported = good is not None
    for c in claims:       # every explicit claim in the note must be backed too
        if supported and not _find_evidence(c, task_id=task_id, goal_id=goal_id, since=None).supported:
            supported = False
    if supported:
        _log("checkpoint", task_id, goal_id, status, True, good["result_seq"], "accepted")
        return CheckpointVerdict(status, note)
    _log("checkpoint", task_id, goal_id, status, False, None, "downgraded")
    return CheckpointVerdict("continue", "I can't confirm that step worked yet; verify it first.", downgraded=True)


def check_digest_lines(lines: Iterable[str], *, since: str | None = None) -> tuple[list[str], list[str]]:
    """Split digest lines into (supported, unsure). A line with no claim passes; a line whose claim has no audit result
    ok row in the lookback window moves to ``unsure``."""
    horizon = since or _ts(_now() - timedelta(hours=DIGEST_LOOKBACK_H))
    ok_lines: list[str] = []
    unsure: list[str] = []
    for line in lines:
        claims = extract(line)
        bad = False
        for c in claims:
            try:
                ev = _find_evidence(c, task_id=None, goal_id=None, since=horizon)
            except Exception:  # noqa: BLE001
                log.exception("digest claim lookup failed")
                ev = Evidence(False)
            _log("digest", None, None, c.sentence, ev.supported, ev.seq, "accepted" if ev.supported else "moved_unsure")
            bad = bad or not ev.supported
        (unsure if bad else ok_lines).append(line)
    return ok_lines, unsure
