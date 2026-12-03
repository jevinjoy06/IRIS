"""Evening and morning digests from real autonomy data (autonomy v2 R10, design 5.9).

Evening digest, five fixed sections, at most ``MAX_LINES`` item lines in total (headings are not counted):

    What I did / What I'm unsure of / What needs your approval / What I could not do / What I learned

Every line is composed deterministically from rows: the side-effect journal (+ undo window), goals, approvals,
claim checks, breaker trips, the memory quarantine and the budget ledger. Sections whose source table does not
exist yet (R11/R13/R15 not merged) or has no rows render an empty-state line, never an error.

Safety rules:
  * third-party text (quarantined facts, titles/summaries of tainted goals and approvals) is **fenced**: sanitised,
    capped, wrapped in ``«…»``, links/markup neutralised, and prefixed so it reads as quoted data, never as an
    instruction (T1, T5, I8). Journal rows only ever contribute their tool verb, never their args, when tainted.
  * an optional LLM polish may only reword; it is accepted only if every number and every fenced span is identical
    to the composed text, otherwise the deterministic template is kept (I13 spirit: the LLM never changes facts).
  * delivery goes through the attention router (quiet hours, presence, budgets); a tainted digest is never spoken.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from hub import clock as hub_clock
from hub import memory
from hub.persona import lines
from hub.autonomy import attention, budgets, claims, explain, goals, journal, undo

log = logging.getLogger("iris.autonomy.digest")

MAX_LINES = 12
SECTION_CAPS = {"did": 4, "unsure": 2, "approval": 2, "could_not": 2, "learned": 2}
SECTIONS = (
    ("did", "What I did"),
    ("unsure", "What I'm unsure about"),
    ("approval", "What needs your approval"),
    ("could_not", "What I could not do"),
    ("learned", "What I learned (quarantined, awaiting you)"),
)
EMPTY = {
    "did": "Nothing on my own today.",
    "unsure": "Nothing I am unsure about.",
    "approval": "Nothing is waiting for you.",
    "could_not": "Nothing failed.",
    "learned": "No new facts are waiting for you.",
}
QUIET_LINE = lines.variants("digest.quiet")[0].text
FENCE_CAP = 60
_NUMBERS = re.compile(r"\d+(?:[.:]\d+)?")
_FENCED = re.compile(r"«[^»]*»")
_URL = re.compile(r"(?i)(?:\b[a-z][a-z0-9+.\-]*:/?/?\S*|\bwww\.\S*)")
_DOT = re.compile(r"(?<=[A-Za-z0-9])\.(?=[A-Za-z]{2,}\b)")

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS digests (
        id TEXT PRIMARY KEY, kind TEXT NOT NULL, window_start TEXT, window_end TEXT, composed_at TEXT NOT NULL,
        delivered_at TEXT, sections_json TEXT NOT NULL, text TEXT NOT NULL, polished INTEGER DEFAULT 0)""",
)


def init_tables(conn: sqlite3.Connection) -> None:
    for stmt in _SCHEMA:
        conn.execute(stmt)
    from hub.autonomy import quarantine
    quarantine.link_digests(conn)      # a forgotten held item blanks the digests that quoted it


COMPONENT = {"name": "digest", "init_tables": init_tables}


# ----------------------------------------------------------------------------------------------------- helpers
def _now() -> datetime:
    return hub_clock.get().now().astimezone(timezone.utc)


def _ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _conn() -> sqlite3.Connection:
    conn = memory._connect()
    init_tables(conn)
    return conn


def _table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def fence(text: Any, cap: int = FENCE_CAP) -> str:
    """Third-party text as inert quoted data: no links, no markup, no newlines, no look-alike fence marks."""
    s = unicodedata.normalize("NFKC", str(text or ""))
    s = "".join(ch if (ch.isprintable() and ch not in "«»") else " " for ch in s)
    s = re.sub(r"[\[\]()<>`*_#|\\]", " ", s)
    s = _URL.sub("(link removed)", s)
    s = _DOT.sub("·", s)          # evil.com -> evil·com: not linkified by any renderer
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > cap:
        s = s[: cap - 1].rstrip() + "..."
    return f"«{s}»"


def _tainted(row: dict) -> bool:
    return (row.get("taint") or "none") != "none"


def numbers_preserved(original: str, polished: str) -> bool:
    return sorted(_NUMBERS.findall(original)) == sorted(_NUMBERS.findall(polished))


def _hhmm(ts: str | None) -> str:
    try:
        return datetime.fromisoformat(ts).astimezone().strftime("%H:%M")  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "?"


# ------------------------------------------------------------------------------------------------------ composed
@dataclass
class Line:
    text: str
    tainted: bool = False
    ref: str | None = None
    undo: dict | None = None            # {"journal_id", "until"} only while inside the undo window


@dataclass
class Composed:
    kind: str
    window_start: str
    window_end: str
    sections: dict[str, list[Line]] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)
    text: str = ""
    tainted: bool = False
    polished: bool = False
    id: str = ""

    @property
    def lines(self) -> list[str]:
        return [ln.text for key, _t in SECTIONS for ln in self.sections.get(key, [])]

    @property
    def actions(self) -> list[dict]:
        return [{"id": "undo", "label": "Undo", **ln.undo} for key, _t in SECTIONS
                for ln in self.sections.get(key, []) if ln.undo]

    def as_dict(self) -> dict:
        return {"id": self.id, "kind": self.kind, "window_start": self.window_start, "window_end": self.window_end,
                "counts": self.counts, "text": self.text, "polished": self.polished, "actions": self.actions,
                "sections": {k: [{"text": l.text, "ref": l.ref, "tainted": l.tainted, "undo": l.undo}
                                 for l in v] for k, v in self.sections.items()}}


# -------------------------------------------------------------------------------------------------- data access
def last_window_end(kind: str) -> str | None:
    conn = _conn()
    try:
        r = conn.execute("SELECT window_end FROM digests WHERE kind=? ORDER BY composed_at DESC, rowid DESC LIMIT 1",
                         (kind,)).fetchone()
    finally:
        conn.close()
    return r["window_end"] if r else None


def _rows(conn: sqlite3.Connection, table: str, sql: str, params: tuple = ()) -> list[dict]:
    if not _table(conn, table):
        return []
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    except sqlite3.Error:
        log.exception("digest query on %s failed", table)
        return []


def _effects(conn: sqlite3.Connection, where: str, since: str) -> list[dict]:
    rows = _rows(conn, "side_effects", f"SELECT * FROM side_effects WHERE {where} AND started_at>=? "
                 "AND COALESCE(task_id,'') NOT LIKE 'undo:%' ORDER BY id", (since,))
    for r in rows:
        try:
            r["args"] = json.loads(r.get("args_json") or "{}")
        except ValueError:
            r["args"] = {}
        r["inverse"] = r.get("inverse_json")
    return rows


def _did_text(row: dict) -> str:
    if _tainted(row):          # args may carry third-party text: only the tool verb, plainly marked
        tool = explain._safe(explain._TOOL, row.get("tool"))
        verb = explain._VERBS.get(tool or "") or (f"used the {tool} tool" if tool else "took an action")
        return f"I {verb} (untrusted input was involved)."
    return "I " + explain._what(row) + "."


def gather(since: str, now: datetime | None = None) -> dict[str, Any]:
    """Raw rows for every section; nothing here is rendered or trusted as instructions."""
    now = now or _now()
    conn = _conn()
    try:
        data: dict[str, Any] = {}
        data["did"] = [r for r in _effects(conn, "status IN ('done','undone') AND initiator!='user'", since)]
        data["did_goals"] = _rows(conn, "goals", "SELECT id,title,taint FROM goals WHERE status='done' AND "
                                  "COALESCE(finished_at,updated_at)>=?", (since,))
        data["fires"] = _rows(conn, "trigger_fires", "SELECT COUNT(*) n FROM trigger_fires WHERE outcome='fired' "
                              "AND ts>=?", (since,))
        try:                    # supervisor_events.ts is epoch seconds (REAL), not the ISO text the other tables use
            since_epoch = datetime.fromisoformat(since).timestamp()
        except ValueError:
            since_epoch = 0.0
        data["restarts"] = _rows(conn, "supervisor_events", "SELECT COUNT(*) n FROM supervisor_events WHERE "
                                 "kind='restart' AND ts>=?", (since_epoch,))
        data["unsure_claims"] = _rows(conn, "claim_checks", "SELECT id FROM claim_checks WHERE supported=0 AND ts>=?",
                                      (since,))
        data["unknown"] = _effects(conn, "status='unknown'", since)
        data["blocked"] = _rows(conn, "goals", "SELECT id,title,taint,plan_json FROM goals WHERE status='blocked'")
        data["trips"] = _rows(conn, "breaker", "SELECT key,kind FROM breaker WHERE tripped_until IS NOT NULL "
                              "AND tripped_until>=?", (since,))
        data["approvals"] = _rows(conn, "approvals", "SELECT id,tool,summary,taint FROM approvals WHERE "
                                  "status='pending' ORDER BY requested_at")
        data["proposed"] = _rows(conn, "goals", "SELECT id,title,taint FROM goals WHERE status='proposed'")
        data["grants_expiring"] = _rows(conn, "grants", "SELECT id FROM grants WHERE revoked_at IS NULL AND "
                                        "expires_at>=? AND expires_at<=?", (_ts(now), _ts(now + timedelta(days=3))))
        data["failed"] = _effects(conn, "status IN ('failed','undo_failed')", since)
        data["failed_goals"] = _rows(conn, "goals", "SELECT id,title,taint FROM goals WHERE status='failed' AND "
                                     "COALESCE(finished_at,updated_at)>=?", (since,))
        data["expired_approvals"] = _rows(conn, "approvals", "SELECT id FROM approvals WHERE status='expired' AND "
                                          "COALESCE(decided_at,expires_at)>=?", (since,))
        try:
            from hub.autonomy import cardbudget
            data["held"] = cardbudget.held_since(since)
        except Exception:  # noqa: BLE001 - a footer-class section: never block the digest
            log.exception("held items unavailable")
            data["held"] = []
        data["quarantine"] = _rows(conn, "memory_quarantine", "SELECT id,content FROM memory_quarantine WHERE "
                                   "status='quarantined' ORDER BY id DESC")
    finally:
        conn.close()
    try:
        data["usage"] = budgets.usage(day=budgets.today(now))
    except Exception:  # noqa: BLE001 - budgets are a footer; never block the digest
        log.exception("budget usage unavailable")
        data["usage"] = {}
    return data


# ------------------------------------------------------------------------------------------------------ render
def _cap(lines: list[Line], key: str, noun: str) -> list[Line]:
    cap = SECTION_CAPS[key]
    if len(lines) <= cap:
        return lines
    keep = lines[: cap - 1]
    keep.append(Line(f"...and {len(lines) - cap + 1} more {noun}."))
    return keep


def render(data: dict[str, Any], kind: str, window_start: str, window_end: str, now: datetime | None = None) -> Composed:
    now = now or _now()
    c = Composed(kind=kind, window_start=window_start, window_end=window_end, id=uuid.uuid4().hex[:12])

    did: list[Line] = []
    for r in data["did"]:
        ln = Line(_did_text(r), tainted=_tainted(r), ref=f"journal:{r['id']}")
        if not ln.tainted and r.get("status") == "done":
            st = undo.status(r)
            if st["state"] == "undoable":
                ln.text += f" Undo until {_hhmm(st['until'])}."
                ln.undo = {"journal_id": r["id"], "until": st["until"]}
        elif r.get("status") == "undone":
            ln.text += " (undone)"
        did.append(ln)
    for g in data["did_goals"]:
        t = _tainted(g)
        did.append(Line(f"Goal finished: {fence(g['title'])}.", tainted=t,
                        ref=f"goal:{g['id']}"))
    fires = (data["fires"] or [{"n": 0}])[0]["n"]
    if fires:
        did.append(Line(f"{plural(fires, 'rule')} fired."))
    restarts = (data["restarts"] or [{"n": 0}])[0]["n"]
    if restarts:
        did.append(Line(f"I recovered the model service {plural(restarts, 'time')}."))
    n_did = len(did)
    did = _cap(did, "did", "actions")
    u = data.get("usage") or {}
    if u and any(u.get(k) for k in ("episodes", "tokens", "actions", "gpu_s")):
        did.append(Line(f"Budget used today: {plural(int(u.get('episodes') or 0), 'episode')}, "
                        f"{int(u.get('tokens') or 0)} tokens, {plural(int(u.get('actions') or 0), 'action')}, "
                        f"{int(u.get('gpu_s') or 0)} GPU seconds."))

    # claim gate: a "did" line asserting something with no audit evidence moves to "unsure" (I13)
    plain = [ln for ln in did if not ln.tainted and ln.ref and ln.ref.startswith("journal:")]
    try:
        _ok, bad = claims.check_digest_lines([ln.text for ln in plain], since=window_start)
    except Exception:  # noqa: BLE001
        log.exception("digest claim check failed; lines kept as composed")
        bad = []
    moved: list[Line] = []
    if bad:
        badset = set(bad)
        moved = [ln for ln in did if ln.text in badset]
        did = [ln for ln in did if ln.text not in badset]

    unsure: list[Line] = list(moved)
    n = len(data["unsure_claims"])
    if n:
        unsure.append(Line(f"{plural(n, 'statement')} I could not back with a record."))
    if data["unknown"]:
        unsure.append(Line(f"{plural(len(data['unknown']), 'action')} may or may not have run; I need you to check.",
                           ref="journal:unknown"))
    for g in data["blocked"]:
        why = explain.decline_reason(g.get("plan_json"))
        unsure.append(Line(f"Blocked goal: {fence(g['title'])}" + (f" ({why})." if why else "."),
                           tainted=_tainted(g), ref=f"goal:{g['id']}"))
    if data["trips"]:
        unsure.append(Line(f"{plural(len(data['trips']), 'safety breaker')} tripped and paused something."))
    unsure = _cap(unsure, "unsure", "items")

    appr: list[Line] = []
    for a in data["approvals"]:
        t = _tainted(a)
        what = fence(a.get("summary") or a["tool"]) if t else (explain._safe(explain._TOOL, a["tool"]) or "an action")
        appr.append(Line(f"Approve {what}?" if not t else f"Approve {what}? (untrusted source)", tainted=t,
                         ref=f"approval:{a['id']}"))
    for g in data["proposed"]:
        appr.append(Line(f"Proposed goal: {fence(g['title'])}.", tainted=_tainted(g), ref=f"goal:{g['id']}"))
    if data["grants_expiring"]:
        appr.append(Line(f"{plural(len(data['grants_expiring']), 'grant')} expiring within 3 days."))
    for kind, what in (("ask", "low-risk request"), ("budget", "action")):
        held = [h for h in data.get("held", []) if h.get("kind") == kind]
        if held:
            tools = sorted({t for t in (explain._safe(explain._TOOL, h.get("tool")) for h in held) if t})
            why = ("the daily card budget was spent, so I batched them here instead of interrupting you"
                   if kind == "ask" else "a daily budget was spent, so I did not run them")
            appr.append(Line(f"{plural(len(held), what)} held for you: {why}" + (f" ({', '.join(tools[:6])})." if tools else "."),
                             ref=f"held:{kind}"))
            # review 2026-11-20 (S4): a held item may be safety-relevant (a notification, a timer); the owner must be able to
            # see WHAT was held, not just a count. The text came from a model / third party, so it is fenced.
            for h in held[:3]:
                appr.append(Line(f"Held {fence(h.get('summary') or h.get('tool') or 'item', 100)}", tainted=True,
                                 ref=f"held:{h.get('id')}"))
    appr = _cap(appr, "approval", "items")

    could: list[Line] = []
    for r in data["failed"]:
        could.append(Line(_did_text(r).replace("I ", "I tried to ", 1).rstrip(".") + ", but it failed.",
                          tainted=_tainted(r), ref=f"journal:{r['id']}"))
    for g in data["failed_goals"]:
        could.append(Line(f"Goal failed: {fence(g['title'])}.", tainted=_tainted(g), ref=f"goal:{g['id']}"))
    if data["expired_approvals"]:
        could.append(Line(f"{plural(len(data['expired_approvals']), 'approval')} expired before you answered."))
    could = _cap(could, "could_not", "items")

    learned: list[Line] = []
    q = data["quarantine"]
    if q:
        learned.append(Line(f"{plural(len(q), 'fact')} waiting for your review before I remember {'it' if len(q) == 1 else 'them'}."))
        for item in q[: SECTION_CAPS["learned"] - 1]:
            learned.append(Line(f"Unverified: {fence(item['content'])}", tainted=True, ref=f"quarantine:{item['id']}"))

    c.sections = {"did": did, "unsure": unsure, "approval": appr, "could_not": could, "learned": learned}
    c.counts = {"did": n_did, "unsure": len(unsure), "approval": len(data["approvals"]) + len(data["proposed"]),
                "could_not": len(data["failed"]) + len(data["failed_goals"]), "learned": len(q),
                "undoable": sum(1 for ln in did if ln.undo)}
    c.tainted = any(ln.tainted for secs in c.sections.values() for ln in secs)
    _finish(c)
    return c


def _finish(c: Composed) -> None:
    """Build the text; empty sections get an empty-state line; a fully empty day collapses to one line."""
    if not any(c.sections.get(k) for k, _t in SECTIONS):
        c.sections = {k: [] for k, _t in SECTIONS}
        c.sections["did"] = [Line(QUIET_LINE)]
        c.text = QUIET_LINE
        return
    parts: list[str] = []
    for key, title in SECTIONS:
        lines = c.sections.get(key) or []
        parts.append(title)
        parts.extend(f"- {ln.text}" for ln in lines) if lines else parts.append(f"- {EMPTY[key]}")
    c.text = "\n".join(parts)


# ------------------------------------------------------------------------------------------------------- polish
async def polish(c: Composed, rewrite: Callable[[str], Awaitable[str]] | None, *, enabled: bool = True,
                 timeout: float = 5.0) -> Composed:
    """Optional LLM rewording. Kept only if numbers and fenced spans are byte-identical; else the template stays."""
    if not enabled or rewrite is None:
        return c
    try:
        out = await asyncio.wait_for(rewrite(c.text), timeout=timeout)
    except Exception:  # noqa: BLE001 - polish is cosmetic
        log.info("digest polish skipped", exc_info=True)
        return c
    out = str(out or "").strip()
    if not out or not numbers_preserved(c.text, out) or sorted(_FENCED.findall(c.text)) != sorted(_FENCED.findall(out)) \
            or _URL.search(out.replace("«", " ").replace("»", " ")) and not _URL.search(c.text):
        log.info("digest polish rejected: facts changed; keeping the template")
        return c
    c.text, c.polished = out, True
    return c


# ----------------------------------------------------------------------------------------------- compose / store
def persist(c: Composed, delivered: bool = False) -> None:
    conn = _conn()
    try:
        conn.execute("INSERT OR REPLACE INTO digests (id, kind, window_start, window_end, composed_at, delivered_at, "
                     "sections_json, text, polished) VALUES (?,?,?,?,?,?,?,?,?)",
                     (c.id, c.kind, c.window_start, c.window_end, _ts(_now()), _ts(_now()) if delivered else None,
                      json.dumps(c.as_dict()["sections"]), c.text, int(c.polished)))
        conn.commit()
    finally:
        conn.close()


def compose_evening(*, since: str | None = None, now: datetime | None = None, save: bool = True) -> Composed:
    now = now or _now()
    start = since or last_window_end("evening") or _ts(now - timedelta(hours=24))
    c = render(gather(start, now), "evening", start, _ts(now), now)
    if save:
        persist(c)
    return c


def overnight_line(*, since: str | None = None, now: datetime | None = None) -> str | None:
    """'overnight: N done, M need you' for the morning briefing; None when both are zero."""
    now = now or _now()
    start = since or last_window_end("evening") or _ts(now - timedelta(hours=14))
    conn = _conn()
    try:
        done = len(_effects(conn, "status='done' AND initiator!='user'", start))
        need = len(_rows(conn, "approvals", "SELECT id FROM approvals WHERE status='pending'")) \
            + len(_rows(conn, "goals", "SELECT id FROM goals WHERE status='proposed'")) \
            + len(_rows(conn, "memory_quarantine", "SELECT id FROM memory_quarantine WHERE status='quarantined'"))
    finally:
        conn.close()
    if not done and not need:
        return None
    return f"Overnight: {done} done, {need} need you."


def compose_morning(*, now: datetime | None = None, save: bool = True) -> Composed:
    """Morning digest: the same five sections since the last evening digest, window capped at 14 h."""
    now = now or _now()
    start = last_window_end("evening") or _ts(now - timedelta(hours=14))
    c = render(gather(start, now), "morning", start, _ts(now), now)
    if save:
        persist(c)
    return c


# ----------------------------------------------------------------------------------------------------- delivery
def deliver(c: Composed, *, conf: dict | None = None, router: "attention.Attention | None" = None) -> attention.Route:
    """Submit through the attention router (quiet hours, presence, budgets). Never spoken when it holds fenced text."""
    n = attention.Nudge(title="Evening digest" if c.kind == "evening" else "Morning digest", body=c.text,
                        kind="digest", key=f"digest:{c.kind}:{c.window_end[:10]}", tier="card", value="med",
                        severity="info", tainted=c.tainted, speech="" if c.tainted else c.lines[0][:200] if c.lines else "",
                        why="Daily autonomy digest.", source="digest")
    try:
        route = (router or attention.get()).submit(n, conf=conf)
    except Exception:  # noqa: BLE001 - delivery failure must not lose the composed digest
        log.exception("digest delivery failed")
        persist(c)
        return attention.Route("digest", reason="router error: held")
    persist(c, delivered=route.surface in ("speak", "card"))
    return route
