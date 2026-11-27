"""Tool Forge F4-b: the PROPOSER. Deterministic, privacy-preserving, never authors anything itself.

Once a day at most it may ask the owner "I keep doing X by hand: want me to write a small tool for it?". Signals come ONLY
from IRIS's own structured tables (trusted structure), never from the text of web pages, files, e-mail or messages:

  (a) repeated multi-step procedures: the same normalised tool sequence, each run successful, at least ``REPEAT_MIN`` times
      within ``WINDOW_DAYS`` on at least ``MIN_DAYS`` distinct days (from ``activity`` step rows; the ``procedures`` table
      contributes its tool-name set and success count, never its step text);
  (b) missing capability: a tool name the model reached for that does not exist (failed step on an unknown tool) or a
      ``capability`` token on a ``task_failed`` row, in at least ``MISSING_MIN`` tasks on ``MIN_DAYS`` days.
  (c) explicit user requests are handled elsewhere.

Everything a card, log line or stored record carries is: tool names (validated identifiers), counts, dates and a hash
signature. No file names, URLs, message text, contacts or memory text ever enter this module's outputs (a test seeds such
rows and greps). Sources that are sensitive-flagged, quarantined or taint-marked are excluded.

Reuse first: before proposing, ``coverage`` compares the candidate with every registry tool, skill, scene and forged tool
(names + descriptions + argument shape). When anything plausibly covers it, nothing is proposed. Err towards silence.

Accepting the card only records an authoring request (``request_authoring``); the F4-a author task consumes it later. This
module never calls a model and never writes a bundle.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable, Mapping

from hub import clock as hub_clock

log = logging.getLogger("iris.forge.proposer")

# ---- thresholds (UD-F9) ---------------------------------------------------------------------------------------------
REPEAT_MIN = 4              # same sequence, successful, at least this many times ...
WINDOW_DAYS = 14            # ... within this many days ...
MIN_DAYS = 2                # ... on at least this many distinct days
MISSING_MIN = 3             # missing-capability tasks needed
SEQ_MIN_TOOLS = 2           # a "multi-step" sequence has at least this many distinct tools
SEQ_MAX_TOOLS = 8
PER_DAY = 1
DECLINE_COOLDOWN_DAYS = 30
DECLINES_TO_PAUSE = 3
PAUSE_DAYS = 14
PENDING_EXPIRY_DAYS = 7
COVERAGE_COVERED = 0.5      # similarity at or above this = "something already does it" (low on purpose)
MAX_EXAMPLE_STEPS = 6

SETTING_ENABLED = "forge_proposals_enabled"   # ADMIN_ONLY; see WIRING.md F4-b (default False until wired)
SETTING_PER_DAY = "forge_proposals_per_day"
SETTING_DRAFTS = "forge_drafts_per_day"

_IDENT = re.compile(r"^[a-z][a-z0-9_]{2,39}$")
_AUTONOMOUS = frozenset({"scheduler", "schedule", "proactive", "goal", "autonomous", "routine", "trigger"})
# tools that must never seed a proposal (meta, memory, secrets)
_NOISE = frozenset({"ask_user", "memory_write", "memory_recall", "recall", "memory_forget", "schedule", "look"})
_TAINT_TEXT = re.compile(r"untrusted|ignore (all |any )?(previous|prior)|system prompt|<\s*/?\s*(system|tool)", re.I)
_MISSING_REASONS = frozenset({"missing_capability", "no_tool", "unknown_tool"})
_TOKEN_STOP = frozenset({"tool", "the", "and", "for", "get", "set", "run", "list", "make"})
_OUTBOUND_TOOLS = frozenset({"gmail_send", "gcal_create_event", "gcal_update_event"})


# ---- small pure helpers ---------------------------------------------------------------------------------------------
def _signature(kind: str, tools: Iterable[str]) -> str:
    raw = kind + "|" + ",".join(tools)
    return f"{kind}:{hashlib.sha256(raw.encode()).hexdigest()[:16]}"


def _tokens(text: str) -> set[str]:
    out = set()
    for w in re.findall(r"[a-z0-9]+", str(text or "").lower().replace("_", " ")):
        if len(w) >= 3 and w not in _TOKEN_STOP:
            out.add(w[:-1] if len(w) > 4 and w.endswith("s") else w)
    return out


def _ident(x: object) -> str | None:
    return x if isinstance(x, str) and _IDENT.match(x) else None


def _truthy(v: object) -> bool:
    return v not in (None, "", 0, False, "0", "false", "none", "None", "[]", "{}")


def _parse_ts(s: object) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(s))
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=hub_clock.get().now().tzinfo)


def _json(s: object) -> dict:
    try:
        v = json.loads(s) if isinstance(s, str) else s
    except (TypeError, ValueError):
        return {}
    return v if isinstance(v, dict) else {}


def _int(v: object) -> int:
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0


# ---- data classes ---------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Signal:
    kind: str                       # "sequence" | "missing"
    signature: str
    tools: tuple[str, ...]          # validated tool names only (for "missing": the wanted name)
    count: int
    days: int
    first_day: str
    last_day: str


@dataclass(frozen=True)
class InventoryItem:
    name: str
    description: str = ""
    args: frozenset[str] = frozenset()
    tools: frozenset[str] = frozenset()      # scenes / skills / forged tools: the tools they call
    kind: str = "tool"                       # tool | skill | scene | forge


@dataclass
class Proposal:
    id: str
    signature: str
    sentence: str
    candidate: dict = field(default_factory=dict)


# ---- inventory (what already exists) --------------------------------------------------------------------------------
def default_inventory() -> list[InventoryItem]:
    """Registry tools + connector tools + scenes + active skills. May raise: ``propose`` then stays silent."""
    items: list[InventoryItem] = []
    from hub.tools import registry
    for d in list(registry.TOOL_DEFINITIONS) + list(registry._EXTENSION_DEFS):
        fn = d.get("function", {})
        props = (fn.get("parameters") or {}).get("properties") or {}
        items.append(InventoryItem(str(fn.get("name", "")), str(fn.get("description", "")), frozenset(props)))
    try:
        for d in registry._connector_definitions():
            fn = d.get("function", {})
            items.append(InventoryItem(str(fn.get("name", "")), str(fn.get("description", "")),
                                       frozenset((fn.get("parameters") or {}).get("properties") or {})))
    except Exception as e:  # noqa: BLE001 - connectors are optional
        log.debug("connector inventory unavailable: %s", type(e).__name__)
    from hub.scenes import store as scenes
    for s in scenes.list_scenes():
        items.append(InventoryItem(str(s.get("name", "")), str(s.get("phrase") or ""), frozenset(),
                                   frozenset(str(x.get("tool")) for x in (s.get("steps") or []) if isinstance(x, dict)),
                                   "scene"))
    from hub.skills import loader
    for name, sk in loader.active().items():
        man = sk.get("manifest") or {}
        items.append(InventoryItem(str(name), str(man.get("description") or ""), frozenset(),
                                   frozenset(str(x.get("tool")) for x in (man.get("steps") or []) if isinstance(x, dict)),
                                   "skill"))
    return items


def coverage(sig: Signal, inventory: Iterable[InventoryItem]) -> tuple[float, str]:
    """(score 0..1, covering item name). Conservative: anything plausible scores high.

    sequence: a scene/skill/forged item that calls most of the same tools, or an item (other than the sequence's own
    tools) whose NAME shares its words with the sequence's tool names. missing: the wanted name's words found in an
    item's name (full weight), description or argument names (0.9 weight)."""
    best, who = 0.0, ""
    want_t = set(sig.tools)
    want_tok: set[str] = set()
    for t in sig.tools:
        want_tok |= _tokens(t)
    for it in inventory:
        if not it.name:
            continue
        s = 0.0
        name_tok, desc_tok = _tokens(it.name), _tokens(it.description) | set(it.args)
        if sig.kind == "sequence":
            if it.tools:
                s = len(want_t & it.tools) / len(want_t)
            shared = name_tok & want_tok
            if it.name not in want_t and len(shared) >= 2 and len(shared) / len(name_tok) >= 0.6:
                s = max(s, 0.9)               # a same-named combo: two or more shared words, most of its name
        elif want_tok:
            s = max(len(want_tok & name_tok) / len(want_tok), len(want_tok & (name_tok | desc_tok)) / len(want_tok) * 0.9)
            if it.name in want_t:
                s = 1.0
        if s > best or (s == best and s > 0 and it.name < who):
            best, who = s, it.name
    return best, who


# ---- state (own tables: the shared automation_proposals CHECK cannot be altered on existing DBs) ----------------------
_DDL = (
    """CREATE TABLE IF NOT EXISTS forge_proposer_cards (
        id TEXT PRIMARY KEY, signature TEXT NOT NULL, status TEXT NOT NULL, created_day TEXT NOT NULL,
        created_at TEXT NOT NULL, decided_at TEXT, sentence TEXT NOT NULL, candidate_json TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_fpc_sig ON forge_proposer_cards(signature, status)",
    "CREATE TABLE IF NOT EXISTS forge_proposer_state (k TEXT PRIMARY KEY, v TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS forge_authoring_requests (
        id TEXT PRIMARY KEY, card_id TEXT NOT NULL UNIQUE, signature TEXT NOT NULL, status TEXT NOT NULL,
        created_at TEXT NOT NULL, candidate_json TEXT NOT NULL)""",
)


def _default_conn() -> sqlite3.Connection:
    from hub import memory
    return memory._connect()


def _default_settings(key: str, default: Any) -> Any:
    try:
        from hub import settings
        return settings.get(key)
    except Exception:  # noqa: BLE001 - unknown key / unreadable: use the safe default
        return default


def _default_labs() -> bool:
    try:
        from hub import labs
        return bool(labs.enabled())
    except Exception:  # noqa: BLE001
        return False


def _default_forge_on() -> bool:
    from hub import forge
    return forge.enabled()


def _default_paused() -> bool:
    try:
        from hub.autonomy import killswitch
        return killswitch.is_paused()
    except Exception:  # noqa: BLE001 - cannot tell: treat as paused
        return True


def _default_allowed() -> frozenset[str]:
    from hub.forge import broker
    return frozenset(broker.FORGE_HOP_ALLOWED)


def _default_read_only(tool: str) -> bool:
    from hub.forge import broker
    return tool in broker.FORGE_HOP_READS


def close_orphan_authoring(conn: Callable[[], sqlite3.Connection] | None = None) -> int:
    """Module-level so the startup sweep needs no Proposer (and no table creation): 0 when the table does not exist."""
    c = (conn or _default_conn)()
    try:
        with c:
            return int(c.execute("UPDATE forge_authoring_requests SET status='failed' WHERE status='running'").rowcount or 0)
    except sqlite3.OperationalError:
        return 0
    finally:
        c.close()


class Proposer:
    """All collaborators are seams with safe defaults, so tests (and the wiring) can inject them."""

    def __init__(self, *, conn: Callable[[], sqlite3.Connection] | None = None,
                 settings_get: Callable[[str, Any], Any] | None = None,
                 labs_on: Callable[[], bool] | None = None, forge_on: Callable[[], bool] | None = None,
                 paused: Callable[[], bool] | None = None, inventory: Callable[[], list[InventoryItem]] | None = None,
                 allowed_tools: Callable[[], frozenset[str]] | None = None,
                 read_only: Callable[[str], bool] | None = None,
                 draft_room: Callable[[], bool] | None = None) -> None:
        self._conn = conn or _default_conn
        self._get = settings_get or _default_settings
        self._labs = labs_on or _default_labs
        self._forge = forge_on or _default_forge_on
        self._paused = paused or _default_paused
        self._inventory = inventory or default_inventory
        self._allowed = allowed_tools or _default_allowed
        self._read_only = read_only or _default_read_only
        self._draft_room = draft_room
        c = self._conn()
        try:
            with c:
                for stmt in _DDL:
                    c.execute(stmt)
        finally:
            c.close()

    # ------------------------------------------------------------------ plumbing
    def _now(self) -> datetime:
        return hub_clock.get().now()

    def _local(self) -> datetime:
        return hub_clock.get().local_now()

    def _q(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        c = self._conn()
        try:
            c.row_factory = sqlite3.Row
            return c.execute(sql, args).fetchall()
        finally:
            c.close()

    def _x(self, sql: str, args: tuple = ()) -> None:
        c = self._conn()
        try:
            with c:
                c.execute(sql, args)
        finally:
            c.close()

    def _state(self, k: str) -> str | None:
        r = self._q("SELECT v FROM forge_proposer_state WHERE k=?", (k,))
        return r[0][0] if r else None

    def _set_state(self, k: str, v: str) -> None:
        self._x("INSERT INTO forge_proposer_state(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))

    # ------------------------------------------------------------------ gates
    def gate(self) -> str:
        """'' when the proposer may run now, else a coarse reason code (never content)."""
        if not _truthy(self._get(SETTING_ENABLED, False)):
            return "proposals_off"
        if not self._labs():
            return "labs_off"
        if not self._forge():
            return "forge_off"
        if self._paused():
            return "paused"
        if _truthy(self._get("quiet", False)):
            return "quiet"
        from hub.autonomy import presence
        if presence.in_quiet_hours(self._local(), str(self._get("quiet_hours", "") or "")):
            return "quiet_hours"
        cap = self._get(SETTING_PER_DAY, PER_DAY)
        cap = PER_DAY if not isinstance(cap, int) or isinstance(cap, bool) else min(cap, PER_DAY)
        if cap <= 0:
            return "per_day_zero"
        if self._draft_room is not None:
            ok = False
            try:
                ok = bool(self._draft_room())
            except Exception:  # noqa: BLE001
                log.warning("forge proposer: draft budget unreadable; not proposing")
            if not ok:
                return "draft_budget"
        else:
            d = self._get(SETTING_DRAFTS, 0)
            if not isinstance(d, int) or isinstance(d, bool) or d <= 0:
                return "draft_budget"
        until = self._state("paused_until")
        if until and (p := _parse_ts(until)) and self._now() < p:
            return "decline_pause"
        self._expire_pending()
        if self._q("SELECT 1 FROM forge_proposer_cards WHERE status='pending' LIMIT 1"):
            return "pending"
        if self._q("SELECT 1 FROM forge_proposer_cards WHERE created_day=? LIMIT 1", (self._local().strftime("%Y-%m-%d"),)):
            return "cadence"
        return ""

    def _expire_pending(self) -> None:
        cut = (self._now() - timedelta(days=PENDING_EXPIRY_DAYS)).isoformat(timespec="seconds")
        self._x("UPDATE forge_proposer_cards SET status='expired', decided_at=? WHERE status='pending' AND created_at<?",
                (self._now().isoformat(timespec="seconds"), cut))

    # ------------------------------------------------------------------ signals
    def _activity(self, since: datetime) -> list[sqlite3.Row]:
        try:
            return self._q("SELECT * FROM activity WHERE ts >= ? ORDER BY ts, rowid", (since.isoformat(),))
        except sqlite3.Error as e:
            log.warning("forge proposer: activity unreadable (%s)", type(e).__name__)
            return []

    def signals(self) -> list[Signal]:
        now = self._now()
        since = now - timedelta(days=WINDOW_DAYS)
        rows = self._activity(since)
        known = {i.name for i in self._inventory()}
        allowed = self._allowed()
        tasks: dict[str, dict] = {}
        for r in rows:
            tid = r["task_id"]
            if not tid:
                continue
            t = tasks.setdefault(tid, {"steps": [], "ok": False, "failed": False, "bad": False, "ts": None,
                                       "unknown": [], "cap": None})
            data = _json(r["data"])
            keys = r.keys()
            if (_truthy(data.get("tainted")) or _truthy(data.get("untrusted_source")) or _truthy(data.get("sensitive"))
                    or _truthy(data.get("quarantined")) or str(data.get("source", "")).lower() in _AUTONOMOUS
                    or r["kind"] in ("memory_saved", "memory_quarantined")
                    or ("sensitive" in keys and _truthy(r["sensitive"]))):
                t["bad"] = True
            ts = _parse_ts(r["ts"])
            if ts and t["ts"] is None:
                t["ts"] = ts
            kind = r["kind"]
            if kind == "step_result":
                tool = _ident(r["tool"])
                if tool is None:
                    t["bad"] = True
                    continue
                if r["ok"] in (1, True):
                    t["steps"].append(tool)
                elif tool not in known and not tool.startswith("forge__"):
                    t["unknown"].append(tool)
            elif kind == "task_finished" and r["ok"] in (1, True):
                t["ok"] = True
            elif kind == "task_failed":
                t["failed"] = True
                cap = _ident(data.get("capability"))
                if cap and str(data.get("reason", "")) in _MISSING_REASONS:
                    t["cap"] = cap
        seq: dict[tuple, list[datetime]] = {}
        miss: dict[str, list[datetime]] = {}
        for t in tasks.values():
            if t["bad"] or t["ts"] is None:
                continue
            if t["ok"] and not t["failed"]:
                s: list[str] = []
                for x in t["steps"]:
                    if x not in s[-1:]:
                        s.append(x)
                if (len(set(s)) >= SEQ_MIN_TOOLS and len(s) <= SEQ_MAX_TOOLS and not (set(s) & _NOISE)
                        and not any(x.startswith("forge__") for x in s)):
                    seq.setdefault(tuple(s), []).append(t["ts"])
            for name in ([t["cap"]] if t["cap"] else []) + t["unknown"][:1]:
                miss.setdefault(name, []).append(t["ts"])
        out: list[Signal] = []
        for tools, stamps in seq.items():
            if not set(tools) <= allowed:      # a forged tool could not call these hops: never propose it
                continue
            sg = self._mk("sequence", tools, stamps, REPEAT_MIN)
            if sg:
                out.append(sg)
        for name, stamps in miss.items():
            sg = self._mk("missing", (name,), stamps, MISSING_MIN)
            if sg:
                out.append(sg)
        out.extend(self._procedure_signals(since, allowed))
        out.sort(key=lambda s: (-s.count, s.signature))
        return out

    @staticmethod
    def _mk(kind: str, tools: tuple[str, ...], stamps: list[datetime], need: int) -> Signal | None:
        days = sorted({s.strftime("%Y-%m-%d") for s in stamps})
        if len(stamps) < need or len(days) < MIN_DAYS:
            return None
        return Signal(kind, _signature(kind, tools), tools, len(stamps), len(days), days[0], days[-1])

    def _procedure_signals(self, since: datetime, allowed: frozenset[str]) -> list[Signal]:
        try:
            rows = self._q("SELECT * FROM procedures")
        except sqlite3.Error:
            return []
        out = []
        for r in rows:
            keys = r.keys()
            if any(k in keys and _truthy(r[k]) for k in ("tainted", "taint", "untrusted", "sensitive", "quarantined")):
                continue
            if _TAINT_TEXT.search(str(r["steps"] or "")) or _TAINT_TEXT.search(str(r["goal"] or "")):
                continue                    # injected-looking text: excluded, and never echoed
            last = _parse_ts(r["last_used"])
            if not last or last < since or _int(r["success_count"]) < REPEAT_MIN:
                continue
            try:
                tools = json.loads(r["tools"] or "[]")
            except ValueError:
                continue
            if not isinstance(tools, list) or not all(_ident(t) for t in tools):
                continue
            names = sorted(set(tools))
            if (len(names) < SEQ_MIN_TOOLS or len(names) > SEQ_MAX_TOOLS or set(names) & _NOISE
                    or not set(names) <= allowed):
                continue
            created = _parse_ts(r["created_at"]) or last
            days = max(1, (last.date() - created.date()).days + 1)
            if days < MIN_DAYS:
                continue
            out.append(Signal("sequence", _signature("sequence", names), tuple(names), _int(r["success_count"]), days,
                              created.strftime("%Y-%m-%d"), last.strftime("%Y-%m-%d")))
        return out

    # ------------------------------------------------------------------ suppression
    def _suppressed(self, signature: str) -> bool:
        cut = (self._now() - timedelta(days=DECLINE_COOLDOWN_DAYS)).isoformat(timespec="seconds")
        return bool(self._q(
            "SELECT 1 FROM forge_proposer_cards WHERE signature=? AND (status IN ('pending','accepted') OR "
            "(status IN ('declined','dismissed') AND decided_at>=?)) LIMIT 1", (signature, cut)))

    # ------------------------------------------------------------------ propose
    def candidate_for(self, sig: Signal) -> dict:
        allowed = self._allowed()
        tools = [t for t in sig.tools if t in allowed] if sig.kind == "sequence" else []
        if all(self._read_only(t) for t in tools):
            risk = "none"
        else:
            risk = "outbound" if any(t in _OUTBOUND_TOOLS for t in tools) else "destructive"
        if sig.kind == "sequence":
            title = "Combine " + ", ".join(sig.tools[:3]) + (" and more" if len(sig.tools) > 3 else "")
            why = (f"Done by hand {sig.count} times on {sig.days} days between {sig.first_day} and {sig.last_day}, "
                   f"each time successfully.")
        else:
            title = f"Add a {sig.tools[0]} tool"
            why = (f"Needed in {sig.count} tasks on {sig.days} days between {sig.first_day} and {sig.last_day}, "
                   f"with nothing that covers it.")
        return {"title": title[:120], "why": why, "example_steps": list(sig.tools[:MAX_EXAMPLE_STEPS]),
                "suggested_tools_called": sorted(tools), "suggested_risk": risk, "signature": sig.signature,
                "kind": sig.kind, "count": sig.count, "window_days": WINDOW_DAYS}

    @staticmethod
    def sentence(cand: Mapping) -> str:
        what = ", ".join(cand.get("example_steps") or []) or "something"
        lead = (f"I keep doing a few steps by hand ({what}; {cand.get('count')} times lately)"
                if cand.get("kind") == "sequence" else f"I keep needing something I cannot do yet ({what})")
        return (f"{lead}: want me to write a small tool for it? It will start in quarantine; nothing runs without "
                f"your approval.")

    def propose(self) -> Proposal | None:
        """At most one new pending card per call and per local day; None when any gate or check says no."""
        why = self.gate()
        if why:
            log.debug("forge proposer: no proposal (%s)", why)
            return None
        try:
            inv = self._inventory()
            sigs = self.signals()
        except Exception as e:  # noqa: BLE001 - never raises into the tick; no content in the log
            log.warning("forge proposer: sources unavailable (%s); not proposing", type(e).__name__)
            return None
        for sg in sigs:
            if self._suppressed(sg.signature):
                continue
            score, _who = coverage(sg, inv)
            if score >= COVERAGE_COVERED:
                log.debug("forge proposer: %s covered (%.2f)", sg.signature, score)
                continue
            cand = self.candidate_for(sg)
            cand["coverage_checked"] = round(score, 2)
            sentence = self.sentence(cand)
            day = self._local().strftime("%Y-%m-%d")
            pid = "fp_" + hashlib.sha256(f"{sg.signature}|{day}".encode()).hexdigest()[:12]
            self._x("INSERT INTO forge_proposer_cards(id, signature, status, created_day, created_at, sentence, "
                    "candidate_json) VALUES(?, ?, 'pending', ?, ?, ?, ?)",
                    (pid, sg.signature, day, self._now().isoformat(timespec="seconds"), sentence, json.dumps(cand)))
            log.info("forge proposer: proposed %s (%d)", sg.signature, sg.count)
            return Proposal(pid, sg.signature, sentence, cand)
        return None

    # ------------------------------------------------------------------ owner decisions
    def pending(self) -> list[dict]:
        return [self._card(r) for r in self._q("SELECT * FROM forge_proposer_cards WHERE status='pending'")]

    @staticmethod
    def _card(r: sqlite3.Row) -> dict:
        return {"id": r["id"], "status": r["status"], "signature": r["signature"], "sentence": r["sentence"],
                "candidate": json.loads(r["candidate_json"])}

    def decide(self, card_id: str, decision: str) -> dict:
        """Owner action ('accepted' | 'declined' | 'dismissed'); the caller (a route behind admin auth) has verified the
        owner. Accepting only queues an authoring request."""
        if decision not in ("accepted", "declined", "dismissed"):
            raise ValueError("decision must be accepted, declined or dismissed")
        rows = self._q("SELECT * FROM forge_proposer_cards WHERE id=?", (card_id,))
        if not rows:
            raise KeyError("no such proposal")
        if rows[0]["status"] != "pending":
            raise ValueError("proposal is not pending")
        self._x("UPDATE forge_proposer_cards SET status=?, decided_at=? WHERE id=?",
                (decision, self._now().isoformat(timespec="seconds"), card_id))
        card = self._card(rows[0])
        if decision == "accepted":
            self._set_state("decline_streak", "0")
            return {"status": "accepted", "request_id": self.request_authoring(card["candidate"], card_id=card_id)}
        streak = int(self._state("decline_streak") or 0) + 1
        if streak >= DECLINES_TO_PAUSE:
            self._set_state("paused_until", (self._now() + timedelta(days=PAUSE_DAYS)).isoformat(timespec="seconds"))
            streak = 0
        self._set_state("decline_streak", str(streak))
        return {"status": decision}

    def request_authoring(self, candidate: Mapping, *, card_id: str | None = None) -> str:
        """Record (never run) an authoring request for the F4-a author task. Idempotent per card."""
        sig = str(candidate.get("signature", ""))
        cid = card_id or ("c_" + hashlib.sha256(sig.encode()).hexdigest()[:12])
        rid = "far_" + hashlib.sha256(cid.encode()).hexdigest()[:12]
        safe = {k: candidate.get(k) for k in ("title", "why", "example_steps", "suggested_tools_called",
                                              "suggested_risk", "signature", "kind", "count") if k in candidate}
        self._x("INSERT OR IGNORE INTO forge_authoring_requests(id, card_id, signature, status, created_at, "
                "candidate_json) VALUES(?, ?, ?, 'queued', ?, ?)",
                (rid, cid, sig, self._now().isoformat(timespec="seconds"), json.dumps(safe)))
        return rid

    def claim_authoring(self) -> dict | None:
        """Atomically take the oldest queued request (``queued`` -> ``running``) for the author task; None when none."""
        c = self._conn()
        try:
            c.row_factory = sqlite3.Row
            with c:
                c.execute("BEGIN IMMEDIATE")
                r = c.execute("SELECT * FROM forge_authoring_requests WHERE status='queued' ORDER BY created_at, id "
                              "LIMIT 1").fetchone()
                if r is None:
                    return None
                c.execute("UPDATE forge_authoring_requests SET status='running' WHERE id=? AND status='queued'", (r["id"],))
                return {"id": r["id"], "signature": r["signature"], "candidate": json.loads(r["candidate_json"])}
        finally:
            c.close()

    def finish_authoring(self, request_id: str, status: str) -> None:
        """``done`` | ``failed`` | ``queued`` (put back: the turn was not attended/typed/clean)."""
        if status not in ("done", "failed", "queued"):
            raise ValueError("bad authoring status")
        self._x("UPDATE forge_authoring_requests SET status=? WHERE id=? AND status='running'", (status, request_id))

    def close_orphan_authoring(self) -> int:
        """F6-7: at startup nothing can be authoring, so a row still ``running`` was left by a crash. Close it as
        ``failed`` (never silently re-run; the owner can accept the proposal again). Returns how many were closed."""
        return close_orphan_authoring(self._conn)

    def authoring_requests(self, status: str = "queued") -> list[dict]:
        return [{"id": r["id"], "signature": r["signature"], "candidate": json.loads(r["candidate_json"])}
                for r in self._q("SELECT * FROM forge_authoring_requests WHERE status=? ORDER BY created_at, id",
                                 (status,))]
