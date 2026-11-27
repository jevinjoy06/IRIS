"""Trigger engine (autonomy v2 R11): deterministic rules turn signals / time / thresholds into bounded actions.

Rule = data (schema-checked, no code, no LLM decision anywhere). ``source`` is one of
``time | event | device | mail | calendar | file | process | threshold``. Actions are ``notify`` and
``add_to_digest`` (both go through the attention router), ``run_goal`` (a goal built from the rule's accepted
``goal_template``) and ``start_episode`` (one bounded ``run_task`` through the lane, UNATTENDED).

Safety properties (each has a test; see tests/test_triggers.py):
  * Caps are checked and counted inside one ``BEGIN IMMEDIATE`` transaction: per-rule ``max_per_day`` and the global
    ``trigger_fires_per_day`` are never exceeded. ``debounce_s`` is exact (a fire at exactly ``debounce_s`` is allowed,
    one second earlier is not; only a real fire restarts the window).
  * ``chain_depth`` > MAX_CHAIN_DEPTH is dropped and audited. Depth comes from the event and, for the goals topic,
    from the goal's own stored provenance, never only from text the event author controls.
  * Paused (kill switch) => no action starts; matching rules log a ``paused`` row; in-flight episodes are cancelled.
  * A trigger fire is UNATTENDED: ``initiator='trigger'``, ``attended=False``, approvals park, so ``hub.autonomy.gate``
    and approvals decide every call. This module never calls grants or approvals; it cannot create one.
  * Taint is sticky and never decreases (rule taint, then max with the event's taint). A fire from a tainted rule or
    event makes a ``proposed`` goal only, runs episodes tainted, and tainted rules are created ``proposed`` and need
    the typed rule name to enable (no one-tap).
  * No event text is interpolated into a goal spec or an episode prompt; notify bodies carry sanitised, capped snippets.
"""
from __future__ import annotations

import asyncio
import fnmatch
import json
import logging
import sqlite3
import uuid
from datetime import datetime, timedelta
from typing import Any, Callable, Mapping

from hub import clock as hub_clock
from hub import events, memory, settings
from hub.autonomy import audit, killswitch, sources

log = logging.getLogger("iris.autonomy.triggers")

SOURCES = frozenset({"time", "event", "device", "mail", "calendar", "file", "process", "threshold"})
ACTIONS = frozenset({"notify", "add_to_digest", "run_goal", "start_episode"})
STATUSES = frozenset({"proposed", "enabled", "disabled", "tripped", "deleted"})
TAINTS = ("none", "low", "strict")
OUTCOMES = frozenset({"fired", "debounced", "capped", "chain_dropped", "paused", "condition_false", "tripped", "error"})
EVENT_TOPICS = ("signals", "devices", "activity", "goals")
MAX_CHAIN_DEPTH = 2
TRIP_AFTER_CAPPED = 50            # capped rows for one rule in one day => the rule trips (owner re-enables)
MAX_RULES = 200
MAX_NAME = 80
BACKFILL_MINUTES = 120
DEFAULTS = {"debounce_s": 60, "max_per_day": 20}
MAX_DEBOUNCE_S = 86400
MAX_PER_DAY_CAP = 1000
EPISODE_STEPS = 6
EPISODE_SECONDS = 120.0
# source -> signal kind prefix the rule listens for; floors are the minimum taint the source implies.
_KIND_PREFIX = {"mail": "mail.", "calendar": "calendar.", "file": "file.", "device": "device.",
                "process": "process.", "threshold": "threshold."}
_TAINT_FLOOR = {"mail": "strict", "calendar": "strict", "file": "low", "process": "low"}
_MATCH_FIELDS = {
    "time": (), "mail": ("from", "from_domain", "label", "subject_contains"),
    "calendar": ("calendar", "title_contains", "offset_min", "op"), "file": ("dir", "glob", "op"),
    "process": ("device", "process", "op"), "device": ("device", "op", "field", "from", "to"),
    "threshold": ("device",), "event": ("topic", "key", "kind", "severity", "data"),
}
_EVENT_DATA_FIELDS = frozenset({"device", "op", "field", "from", "to", "metric", "dir", "name", "process", "status",
                                "calendar", "label", "from_domain"})
_ACTION_FIELDS = {"notify": ("type", "title", "text", "severity", "tier"),
                  "add_to_digest": ("type", "title", "text", "severity"),
                  "run_goal": ("type",), "start_episode": ("type", "prompt", "max_steps")}
_SEVERITIES = ("info", "warn", "critical")
_OPS = {"<": lambda a, b: a < b, "<=": lambda a, b: a <= b, ">": lambda a, b: a > b, ">=": lambda a, b: a >= b}

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS trigger_rules (id TEXT PRIMARY KEY, name TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('proposed','enabled','disabled','tripped','deleted')),
  source TEXT NOT NULL, match_json TEXT NOT NULL DEFAULT '{}', cron TEXT, threshold_json TEXT,
  cond_json TEXT NOT NULL DEFAULT '[]', action_json TEXT NOT NULL, goal_template_json TEXT,
  limits_json TEXT NOT NULL, taint TEXT NOT NULL DEFAULT 'none', origin TEXT NOT NULL, created_via TEXT NOT NULL,
  provenance_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  last_fired_at TEXT, fires_day TEXT, fires_today INTEGER NOT NULL DEFAULT 0, tripped_until TEXT)""",
    """CREATE TABLE IF NOT EXISTS trigger_fires (id INTEGER PRIMARY KEY AUTOINCREMENT, rule_id TEXT NOT NULL, ts TEXT NOT NULL,
  event_id TEXT, event_source TEXT, chain_depth INTEGER NOT NULL DEFAULT 0, taint TEXT NOT NULL DEFAULT 'none',
  outcome TEXT NOT NULL CHECK (outcome IN ('fired','debounced','capped','chain_dropped','paused','condition_false',
  'tripped','error')), action_ref TEXT, audit_seq INTEGER)""",
    """CREATE TABLE IF NOT EXISTS threshold_state (rule_id TEXT NOT NULL, key TEXT NOT NULL, armed INTEGER NOT NULL DEFAULT 1,
  last_value REAL, above_since TEXT, PRIMARY KEY (rule_id, key))""",
    "CREATE INDEX IF NOT EXISTS idx_trigger_fires_rule ON trigger_fires(rule_id, ts)",
    # additive (chaos R21): one fired cron minute per rule, ever. A separate keyed table (not a UNIQUE index on
    # trigger_fires) so a database that already holds duplicate fired rows still migrates.
    """CREATE TABLE IF NOT EXISTS trigger_fire_keys (rule_id TEXT NOT NULL, event_id TEXT NOT NULL, ts TEXT NOT NULL,
  PRIMARY KEY (rule_id, event_id))""",
)


class TriggerError(ValueError):
    pass


class NotFound(TriggerError):
    pass


class IllegalTransition(TriggerError):
    pass


class NeedsConfirmation(TriggerError):
    """A tainted rule is enabled only with the typed rule name."""


_BACKFILL_KEYS = ("""INSERT OR IGNORE INTO trigger_fire_keys (rule_id, event_id, ts) SELECT rule_id, event_id, MIN(ts) FROM trigger_fires
  WHERE outcome = 'fired' AND event_id LIKE 'cron:%' GROUP BY rule_id, event_id""")


def init_tables(conn: sqlite3.Connection) -> None:
    fresh = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='trigger_fire_keys'").fetchone() is None
    for stmt in _SCHEMA:
        conn.execute(stmt)
    if fresh:      # migration on an existing database: seed the keys from the cron minutes that already fired
        conn.execute(_BACKFILL_KEYS)
        conn.commit()


def _conn() -> sqlite3.Connection:
    conn = memory._connect()
    init_tables(conn)
    return conn


# Bumped after every write to trigger_rules so Engine.tick can reuse its rule snapshot instead of re-reading the
# database once a second (a simulated day is 86,400 ticks). Out-of-band edits are picked up by the periodic rescan.
_RULES_REV = 0
RESCAN_S = 300.0


def _bump_rev() -> None:
    global _RULES_REV
    _RULES_REV += 1


def _local_now() -> datetime:
    return hub_clock.get().local_now()


def _ts(dt: datetime | None = None) -> str:
    return (dt or _local_now()).isoformat(timespec="microseconds")


def _max_taint(*ts: Any) -> str:
    """Highest of the given taint labels; anything unknown counts as strict (fail closed)."""
    rank = 0
    for t in ts:
        r = TAINTS.index(t) if t in TAINTS else 2
        rank = max(rank, r)
    return TAINTS[rank]


# ------------------------------------------------------------------------------------------------ validation

def _text(v: Any, name: str, cap: int, required: bool = False) -> str:
    if v is None:
        v = ""
    if not isinstance(v, str):
        raise TriggerError(f"{name} must be a string")
    v = v.strip()
    if required and not v:
        raise TriggerError(f"{name} is required")
    if len(v) > cap:
        raise TriggerError(f"{name} is longer than {cap} characters")
    return v


def _int(v: Any, name: str, lo: int, hi: int) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise TriggerError(f"{name} must be an integer in {lo}..{hi}")
    return v


_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))


def parse_cron(expr: str) -> tuple[tuple[frozenset[int], bool], ...]:
    """5-field cron ``m h dom mon dow`` (lists, ranges, steps, ``*``) -> per-field (allowed set, is_wildcard)."""
    parts = str(expr or "").split()
    if len(parts) != 5:
        raise TriggerError("cron needs exactly 5 fields: minute hour day-of-month month day-of-week")
    out = []
    for part, (lo, hi) in zip(parts, _RANGES):
        vals: set[int] = set()
        for item in part.split(","):
            rng, _, step_s = item.partition("/")
            try:
                step = int(step_s) if step_s else 1
                if step < 1:
                    raise ValueError
                if rng == "*":
                    a, b = lo, hi
                elif "-" in rng:
                    a_s, b_s = rng.split("-", 1)
                    a, b = int(a_s), int(b_s)
                else:
                    a = int(rng)
                    b = hi if step_s else a
            except ValueError as e:
                raise TriggerError(f"bad cron field {part!r}") from e
            if a < lo or b > hi or a > b:
                raise TriggerError(f"cron field {part!r} is out of range {lo}..{hi}")
            vals.update(range(a, b + 1, step))
        if (lo, hi) == (0, 7) and 7 in vals:
            vals.add(0)
        out.append((frozenset(vals), part.startswith("*") and "/" not in part))
    return tuple(out)


def cron_matches(parsed: tuple, minute: datetime) -> bool:
    """``minute`` is a local wall-clock time. Day-of-month and day-of-week are OR-ed when both are restricted."""
    (mi, _), (hr, _), (dom, dom_any), (mon, _), (dow, dow_any) = parsed
    if minute.minute not in mi or minute.hour not in hr or minute.month not in mon:
        return False
    cron_dow = (minute.weekday() + 1) % 7
    dom_ok, dow_ok = minute.day in dom, cron_dow in dow
    if dom_any and dow_any:
        return True
    if dom_any:
        return dow_ok
    if dow_any:
        return dom_ok
    return dom_ok or dow_ok


def _validate_match(source: str, match: Any) -> dict:
    if match is None:
        match = {}
    if not isinstance(match, dict):
        raise TriggerError("match must be an object")
    allowed = _MATCH_FIELDS[source]
    out: dict[str, Any] = {}
    for k, v in match.items():
        if k not in allowed:
            raise TriggerError(f"match field {k!r} is not allowed for source {source!r}")
        if k == "data":
            if not isinstance(v, dict) or len(v) > 6:
                raise TriggerError("match.data must be an object of at most 6 whitelisted fields")
            for dk, dv in v.items():
                if dk not in _EVENT_DATA_FIELDS or not isinstance(dv, (str, int, float)) or isinstance(dv, bool):
                    raise TriggerError(f"match.data.{dk} is not allowed")
            out[k] = dict(v)
        elif k == "offset_min":
            out[k] = _int(v, "offset_min", -10080, 10080)
        elif k == "topic":
            if v not in EVENT_TOPICS:
                raise TriggerError(f"topic must be one of {list(EVENT_TOPICS)}")
            out[k] = v
        else:
            out[k] = _text(v, f"match.{k}", 120, required=True)
    if source == "event" and "topic" not in out:
        raise TriggerError("an event rule needs match.topic")
    return out


def _validate_threshold(th: Any) -> dict:
    if not isinstance(th, dict):
        raise TriggerError("a threshold rule needs threshold {metric, op, value}")
    if th.get("metric") not in sources.METRICS:
        raise TriggerError(f"threshold.metric must be one of {list(sources.METRICS)}")
    if th.get("op") not in _OPS:
        raise TriggerError(f"threshold.op must be one of {list(_OPS)}")
    out = {"metric": th["metric"], "op": th["op"]}
    for k, lo, hi, default in (("value", -1e9, 1e9, None), ("hysteresis", 0, 1e9, 0), ("sustain_s", 0, 86400, 0)):
        v = th.get(k, default)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or not lo <= v <= hi:
            raise TriggerError(f"threshold.{k} must be a number in {lo}..{hi}")
        out[k] = v
    return out


def _validate_conds(conds: Any) -> list[dict]:
    if conds is None:
        return []
    if not isinstance(conds, list) or len(conds) > 6:
        raise TriggerError("conditions must be a list of at most 6")
    out = []
    for c in conds:
        if not isinstance(c, dict):
            raise TriggerError("a condition must be an object")
        t = c.get("type")
        if t == "time_window":
            for k in ("start", "end"):
                _hhmm(c.get(k))
            out.append({"type": t, "start": c["start"], "end": c["end"]})
        elif t == "weekday":
            days = c.get("days")
            if not isinstance(days, list) or not days or not all(isinstance(d, int) and not isinstance(d, bool)
                                                                 and 0 <= d <= 6 for d in days):
                raise TriggerError("weekday.days must be a list of 0 (Mon) .. 6 (Sun)")
            out.append({"type": t, "days": sorted(set(days))})
        else:
            raise TriggerError("condition type must be time_window or weekday")
    return out


def _hhmm(v: Any) -> int:
    try:
        h, m = str(v).split(":")
        h, m = int(h), int(m)
    except ValueError as e:
        raise TriggerError("time must be HH:MM") from e
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise TriggerError("time must be HH:MM")
    return h * 60 + m


def _validate_action(action: Any) -> dict:
    if not isinstance(action, dict) or action.get("type") not in ACTIONS:
        raise TriggerError(f"action.type must be one of {sorted(ACTIONS)}")
    t = action["type"]
    out: dict[str, Any] = {"type": t}
    for k, v in action.items():
        if k not in _ACTION_FIELDS[t]:
            raise TriggerError(f"action field {k!r} is not allowed for {t}")
        if k == "type":
            continue
        if k == "severity":
            if v not in _SEVERITIES:
                raise TriggerError(f"severity must be one of {list(_SEVERITIES)}")
            out[k] = v
        elif k == "tier":
            if v not in ("digest", "card"):
                raise TriggerError("a trigger may ask for tier 'card' or 'digest' only (never an interrupt)")
            out[k] = v
        elif k == "max_steps":
            out[k] = _int(v, "max_steps", 1, EPISODE_STEPS)
        else:
            out[k] = _text(v, k, 400 if k == "prompt" else 200, required=(k == "prompt"))
    if t == "start_episode" and "prompt" not in out:
        raise TriggerError("start_episode needs a prompt")
    return out


def _validate_template(tpl: Any) -> dict:
    if not isinstance(tpl, dict) or set(tpl) - {"title", "spec", "budget"}:
        raise TriggerError("goal_template is {title, spec?, budget?}")
    out = {"title": _text(tpl.get("title"), "goal_template.title", 120, required=True),
           "spec": _text(tpl.get("spec"), "goal_template.spec", 2000)}
    if tpl.get("budget") is not None:
        if not isinstance(tpl["budget"], dict):
            raise TriggerError("goal_template.budget must be an object")
        from hub.autonomy import goals
        try:     # W3 audit L6: a bad budget fails at rule creation, not at fire time after the fire was counted
            out["budget"] = goals.normalize_budget(tpl["budget"])
        except goals.GoalError as e:
            raise TriggerError(f"goal_template.budget: {e}") from None
    return out


def _validate_limits(limits: Any) -> dict:
    limits = dict(limits or {})
    if set(limits) - {"debounce_s", "max_per_day", "sustain_s"}:
        raise TriggerError("limits are debounce_s, max_per_day, sustain_s")
    out = {"debounce_s": _int(limits.get("debounce_s", DEFAULTS["debounce_s"]), "debounce_s", 0, MAX_DEBOUNCE_S),
           "max_per_day": _int(limits.get("max_per_day", DEFAULTS["max_per_day"]), "max_per_day", 1, MAX_PER_DAY_CAP)}
    if "sustain_s" in limits:
        out["sustain_s"] = _int(limits["sustain_s"], "sustain_s", 1, 86400)
    return out


def normalize_spec(spec: Mapping) -> dict:
    """Schema-check a rule spec; raises TriggerError. Pure."""
    if not isinstance(spec, Mapping):
        raise TriggerError("rule must be an object")
    source = spec.get("source")
    if source not in SOURCES:
        raise TriggerError(f"source must be one of {sorted(SOURCES)}")
    out: dict[str, Any] = {"name": _text(spec.get("name"), "name", MAX_NAME, required=True), "source": source,
                           "match": _validate_match(source, spec.get("match")), "cron": None, "at": None,
                           "threshold": None, "conds": _validate_conds(spec.get("conditions")),
                           "action": _validate_action(spec.get("action")),
                           "limits": _validate_limits(spec.get("limits")), "goal_template": None}
    if source == "time":
        if bool(spec.get("cron")) == bool(spec.get("at")):
            raise TriggerError("a time rule needs exactly one of cron or at")
        if spec.get("cron"):
            parse_cron(spec["cron"])
            out["cron"] = _text(spec["cron"], "cron", 60)
        else:
            try:
                at = datetime.fromisoformat(str(spec["at"]))
            except ValueError as e:
                raise TriggerError("at must be an ISO datetime") from e
            out["at"] = at.isoformat()
    elif spec.get("cron") or spec.get("at"):
        raise TriggerError("cron/at only apply to a time rule")
    if source == "threshold":
        out["threshold"] = _validate_threshold(spec.get("threshold"))
    elif spec.get("threshold"):
        raise TriggerError("threshold only applies to a threshold rule")
    if out["action"]["type"] == "run_goal":
        out["goal_template"] = _validate_template(spec.get("goal_template"))
    elif spec.get("goal_template"):
        raise TriggerError("goal_template only applies to run_goal")
    if "sustain_s" in out["limits"] and not (source == "device" and out["match"].get("op") == "disconnected"):
        raise TriggerError("limits.sustain_s only applies to a device disconnected rule")
    return out


# ------------------------------------------------------------------------------------------------ rule store

def _row(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["match"] = json.loads(d.pop("match_json") or "{}")
    d["conds"] = json.loads(d.pop("cond_json") or "[]")
    d["action"] = json.loads(d.pop("action_json"))
    d["limits"] = json.loads(d.pop("limits_json"))
    d["threshold"] = json.loads(d.pop("threshold_json")) if d.get("threshold_json") else None
    d.pop("threshold_json", None)
    d["goal_template"] = json.loads(d.pop("goal_template_json")) if d.get("goal_template_json") else None
    d.pop("goal_template_json", None)
    d["provenance"] = json.loads(d.pop("provenance_json") or "{}")
    return d


def _audit(action: str, rule_id: str, *, taint: str = "", actor: str = "system", decision: str = "", **detail: Any) -> int | None:
    try:
        return audit.record(actor, action, "trigger_rule", rule_id, initiator="trigger", source="triggers",
                            taint=taint, decision=decision, detail=detail)
    except Exception:  # noqa: BLE001 - never lose the rule over an audit write failure, but say so
        log.exception("audit write failed for trigger %s", rule_id)
        return None


def create_rule(spec: Mapping, *, origin: str = "user", created_via: str = "rest", taint: str = "none",
                provenance: Mapping | None = None, enabled: bool = True, actor: str = "user") -> dict:
    """Create a rule. ``enabled`` is honoured only for an untainted, user-origin rule created through the admin
    REST/UI; anything else (proposal, tool, tainted context) is ``proposed`` and needs an owner enable."""
    if origin not in ("user", "proposal"):
        raise TriggerError("origin must be user or proposal")
    if taint not in TAINTS:
        raise TriggerError(f"taint must be one of {list(TAINTS)}")
    norm = normalize_spec(spec)
    status = "enabled" if (enabled and origin == "user" and created_via in ("rest", "ui") and taint == "none") else "proposed"
    now = _ts()
    rid = uuid.uuid4().hex[:12]
    conn = _conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        n = conn.execute("SELECT COUNT(*) FROM trigger_rules WHERE status != 'deleted'").fetchone()[0]
        if n >= MAX_RULES:
            conn.rollback()
            raise TriggerError(f"at most {MAX_RULES} rules")
        conn.execute(
            "INSERT INTO trigger_rules (id, name, status, source, match_json, cron, threshold_json, cond_json, action_json, "
            "goal_template_json, limits_json, taint, origin, created_via, provenance_json, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (rid, norm["name"], status, norm["source"], json.dumps(norm["match"]), norm["cron"] or norm["at"],
             json.dumps(norm["threshold"]) if norm["threshold"] else None, json.dumps(norm["conds"]),
             json.dumps(norm["action"]), json.dumps(norm["goal_template"]) if norm["goal_template"] else None,
             json.dumps(norm["limits"]), taint, origin, created_via, json.dumps(dict(provenance or {})), now, now))
        conn.commit()
        _bump_rev()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _audit("trigger_rule_create", rid, taint=taint, actor=actor if actor in audit.ACTORS else "system",
           name=norm["name"], status=status, origin=origin, via=created_via)
    return get_rule(rid)


def propose_rule(spec: Mapping, *, taint: str = "none", provenance: Mapping | None = None) -> dict:
    """Agent/tool entry: always a ``proposed`` rule (invariant I3: only an admin human enables)."""
    return create_rule(spec, origin="proposal", created_via="tool", taint=taint, provenance=provenance, enabled=False,
                       actor="iris")


def get_rule(rule_id: str) -> dict:
    conn = _conn()
    try:
        r = conn.execute("SELECT * FROM trigger_rules WHERE id = ?", (rule_id,)).fetchone()
    finally:
        conn.close()
    if r is None:
        raise NotFound(f"no rule {rule_id!r}")
    return _row(r)


def list_rules(status: str | None = None) -> list[dict]:
    conn = _conn()
    try:
        if status:
            rows = conn.execute("SELECT * FROM trigger_rules WHERE status = ? ORDER BY created_at", (status,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM trigger_rules WHERE status != 'deleted' ORDER BY created_at").fetchall()
    finally:
        conn.close()
    return [_row(r) for r in rows]


def list_fires(rule_id: str | None = None, limit: int = 100) -> list[dict]:
    conn = _conn()
    try:
        if rule_id:
            rows = conn.execute("SELECT * FROM trigger_fires WHERE rule_id = ? ORDER BY id DESC LIMIT ?",
                                (rule_id, int(limit))).fetchall()
        else:
            rows = conn.execute("SELECT * FROM trigger_fires ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


_MOVES = {"proposed": {"enabled", "disabled", "deleted"}, "enabled": {"disabled", "tripped", "deleted"},
          "disabled": {"enabled", "deleted"}, "tripped": {"enabled", "disabled", "deleted"}, "deleted": set()}


def set_status(rule_id: str, to: str, *, actor: str = "user", confirm_name: str | None = None, reason: str = "") -> dict:
    """Move a rule along the state machine. Called by the owner (admin REST) or the engine (trip). Enabling a tainted
    rule needs ``confirm_name`` == the rule name (typed), never a bare click."""
    if to not in STATUSES:
        raise TriggerError(f"unknown status {to!r}")
    cur = get_rule(rule_id)
    if to not in _MOVES[cur["status"]]:
        raise IllegalTransition(f"rule {rule_id}: {cur['status']} -> {to} is not allowed")
    if to == "enabled" and cur["taint"] != "none" and confirm_name != cur["name"]:
        raise NeedsConfirmation("this rule came from untrusted content: type its exact name to enable it")
    conn = _conn()
    try:
        conn.execute("UPDATE trigger_rules SET status = ?, updated_at = ?, tripped_until = NULL WHERE id = ?",
                     (to, _ts(), rule_id))
        conn.commit()
        _bump_rev()
    finally:
        conn.close()
    _audit("trigger_rule_status", rule_id, taint=cur["taint"], actor=actor if actor in audit.ACTORS else "system",
           **{"from": cur["status"], "to": to, "reason": reason[:200]})
    return get_rule(rule_id)


def raise_taint(rule_id: str, taint: str) -> dict:
    """Sticky taint (I9): only ever raised."""
    cur = get_rule(rule_id)
    new = _max_taint(cur["taint"], taint)
    if new != cur["taint"]:
        conn = _conn()
        try:
            conn.execute("UPDATE trigger_rules SET taint = ?, updated_at = ? WHERE id = ?", (new, _ts(), rule_id))
            conn.commit()
            _bump_rev()
        finally:
            conn.close()
    return get_rule(rule_id)


# ------------------------------------------------------------------------------------------------ matching

def _event_view(topic: str, payload: Any) -> dict:
    p = payload if isinstance(payload, dict) else {}
    data = p.get("data") if isinstance(p.get("data"), dict) else {}
    kind = str(p.get("kind") or p.get("type") or "")
    if topic == "goals" and isinstance(p.get("goal"), dict):
        kind = kind or "goal." + str(p["goal"].get("status") or "")
        data = {"status": p["goal"].get("status"), **data}
    return {"topic": topic, "kind": kind, "key": str(p.get("key") or ""), "severity": str(p.get("severity") or ""),
            "data": data, "taint": p.get("taint")}


def _eq(a: Any, b: Any) -> bool:
    return str(a).casefold() == str(b).casefold()


def _match_event(rule: dict, ev: dict) -> bool:
    src, m = rule["source"], rule["match"]
    if src == "event":
        if ev["topic"] != m.get("topic"):
            return False
        for k in ("key", "kind", "severity"):
            if k in m and not _eq(ev[k], m[k]):
                return False
        return all(k in ev["data"] and _eq(ev["data"][k], v) for k, v in (m.get("data") or {}).items())
    if ev["topic"] != "signals" or not ev["kind"].startswith(_KIND_PREFIX.get(src, "\0")):
        return False
    d = ev["data"]
    if src == "threshold":
        th = rule["threshold"] or {}
        if d.get("metric") != th.get("metric") or not isinstance(d.get("value"), (int, float)):
            return False
        return "device" not in m or _eq(d.get("device", ""), m["device"])
    for k, v in m.items():
        if k == "subject_contains":
            if str(v).casefold() not in str(d.get("subject", "")).casefold():
                return False
        elif k == "title_contains":
            if str(v).casefold() not in str(d.get("title", "")).casefold():
                return False
        elif k == "glob":
            if not fnmatch.fnmatch(str(d.get("name", "")).casefold(), str(v).casefold()):
                return False
        elif k == "offset_min":
            if d.get("offset_min") != v:
                return False
        elif not _eq(d.get(k, ""), v):
            return False
    return True


def _conds_ok(conds: list[dict], now: datetime) -> bool:
    for c in conds:
        if c["type"] == "weekday":
            if now.weekday() not in c["days"]:
                return False
        else:
            cur, a, b = now.hour * 60 + now.minute, _hhmm(c["start"]), _hhmm(c["end"])
            if not (a <= cur < b if a <= b else (cur >= a or cur < b)):
                return False
    return True


def _depth_of(topic: str, ev: dict, payload: Any) -> int:
    depth = 0
    p = payload if isinstance(payload, dict) else {}
    for v in (p.get("chain_depth"), ev["data"].get("chain_depth")):
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            depth = max(depth, v)
    if topic == "goals" and isinstance(p.get("goal"), dict) and p["goal"].get("id"):
        try:
            from hub.autonomy import goals
            prov = goals.get(str(p["goal"]["id"])).get("provenance") or {}
            v = prov.get("chain_depth")
            if isinstance(v, int) and not isinstance(v, bool):
                depth = max(depth, v)
        except Exception:  # noqa: BLE001 - unknown goal: depth comes from the payload only
            log.debug("goal depth lookup failed", exc_info=True)
    return depth


def _event_taint(src: str, ev: dict) -> str:
    return _max_taint(_TAINT_FLOOR.get(src, "none"), ev["taint"] if ev["taint"] is not None else "none")


# ------------------------------------------------------------------------------------------------ the engine

class Engine:
    """Evaluates rules against events and clock ticks. All collaborators are injectable (tests, sim)."""

    def __init__(self, *, notify: Callable[[Any], Any] | None = None,
                 run_episode: Callable[..., Any] | None = None, paused: Callable[[], bool] | None = None,
                 global_cap: Callable[[], int] | None = None) -> None:
        self._notify = notify
        self._run_episode = run_episode
        self._paused = paused or killswitch.is_paused
        self._global_cap = global_cap or (lambda: int(settings.get("trigger_fires_per_day")))
        self._last_minute: datetime | None = None
        self._pending: dict[tuple[str, str], tuple[float, dict]] = {}    # (rule, device) -> (due epoch, event)
        self._tasks: set[asyncio.Task] = set()
        self.episodes_started = 0

    # ---- recording / atomic caps
    def _record(self, conn: sqlite3.Connection, rule_id: str, outcome: str, *, event_id: str, source: str, depth: int,
                taint: str, action_ref: str = "", audit_seq: int | None = None) -> int:
        cur = conn.execute(
            "INSERT INTO trigger_fires (rule_id, ts, event_id, event_source, chain_depth, taint, outcome, action_ref, audit_seq) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (rule_id, _ts(), event_id[:120], source, depth, taint, outcome, action_ref, audit_seq))
        fid = int(cur.lastrowid)
        if fid % 500 == 0:   # bounded log: keep every real fire, thin the noise
            conn.execute("DELETE FROM trigger_fires WHERE outcome != 'fired' AND id < ?", (fid - 20000,))
        return fid

    def _gate(self, rule: dict, *, event_id: str, source: str, depth: int, taint: str, now: datetime) -> tuple[str, int]:
        """Debounce + caps + count, in one write transaction. Returns (outcome, fire row id)."""
        day = now.date().isoformat()
        conn = _conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            r = conn.execute("SELECT status, last_fired_at, fires_day, fires_today FROM trigger_rules WHERE id = ?",
                             (rule["id"],)).fetchone()
            kw = dict(event_id=event_id, source=source, depth=depth, taint=taint)
            if r is None or r["status"] != "enabled":
                conn.rollback()
                return "error", 0
            lim = rule["limits"]
            if r["last_fired_at"] and lim["debounce_s"] > 0:
                last = datetime.fromisoformat(r["last_fired_at"])
                if (now - last).total_seconds() < lim["debounce_s"]:
                    fid = self._record(conn, rule["id"], "debounced", **kw)
                    conn.commit()
                    return "debounced", fid
            if event_id.startswith("cron:") and conn.execute(
                    "SELECT 1 FROM trigger_fire_keys WHERE rule_id = ? AND event_id = ?", (rule["id"], event_id[:120])).fetchone():
                fid = self._record(conn, rule["id"], "debounced", **kw)      # this cron minute already fired (restart)
                conn.commit()
                return "debounced", fid
            fired_today = r["fires_today"] if r["fires_day"] == day else 0
            global_today = conn.execute("SELECT COUNT(*) FROM trigger_fires WHERE outcome = 'fired' AND ts >= ?",
                                        (day,)).fetchone()[0]
            if fired_today >= lim["max_per_day"] or global_today >= self._global_cap():
                fid = self._record(conn, rule["id"], "capped", **kw)
                capped = conn.execute("SELECT COUNT(*) FROM trigger_fires WHERE rule_id = ? AND outcome = 'capped' AND ts >= ?",
                                      (rule["id"], day)).fetchone()[0]
                if capped >= TRIP_AFTER_CAPPED:
                    conn.execute("UPDATE trigger_rules SET status = 'tripped', updated_at = ? WHERE id = ?",
                                 (_ts(now), rule["id"]))
                    self._record(conn, rule["id"], "tripped", **kw)
                conn.commit()
                _bump_rev()
                return "capped", fid
            fid = self._record(conn, rule["id"], "fired", **kw)
            if event_id.startswith("cron:"):          # same transaction as the fired row: both or neither
                conn.execute("INSERT OR IGNORE INTO trigger_fire_keys (rule_id, event_id, ts) VALUES (?,?,?)",
                             (rule["id"], event_id[:120], _ts(now)))
            conn.execute("UPDATE trigger_rules SET last_fired_at = ?, fires_day = ?, fires_today = ? WHERE id = ?",
                         (_ts(now), day, fired_today + 1, rule["id"]))
            conn.commit()
            _bump_rev()
            return "fired", fid
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _note(self, rule_id: str, outcome: str, **kw: Any) -> None:
        conn = _conn()
        try:
            self._record(conn, rule_id, outcome, **kw)
            conn.commit()
        finally:
            conn.close()

    def _link_audit(self, fid: int, seq: int | None) -> None:
        if fid and seq:
            conn = _conn()
            try:
                conn.execute("UPDATE trigger_fires SET audit_seq = ? WHERE id = ?", (seq, fid))
                conn.commit()
            finally:
                conn.close()

    # ---- one candidate fire
    def _consider(self, rule: dict, *, event_id: str, source: str, depth: int, ev_taint: str, now: datetime,
                  summary: dict) -> str:
        taint = _max_taint(rule["taint"], ev_taint)
        kw = dict(event_id=event_id, source=source, depth=depth, taint=taint)
        if self._paused():
            self._note(rule["id"], "paused", **kw)
            return "paused"
        if depth > MAX_CHAIN_DEPTH:
            seq = _audit("trigger_chain_dropped", rule["id"], taint=taint, decision="DENY", depth=depth, event=event_id[:80])
            conn = _conn()
            try:
                self._record(conn, rule["id"], "chain_dropped", audit_seq=seq, **kw)
                conn.commit()
            finally:
                conn.close()
            return "chain_dropped"
        if not _conds_ok(rule["conds"], now):
            self._note(rule["id"], "condition_false", **kw)
            return "condition_false"
        try:
            outcome, fid = self._gate(rule, now=now, **kw)
        except Exception:  # noqa: BLE001 - a broken store must not fire the action
            log.exception("trigger gate failed for %s", rule["id"])
            return "error"
        if outcome != "fired":
            return outcome
        seq = _audit("trigger_fire", rule["id"], taint=taint, decision="ALLOW", act=rule["action"]["type"],
                     depth=depth, source=source)
        self._link_audit(fid, seq)
        try:
            ref = self._act(rule, taint=taint, depth=depth, summary=summary)
            if ref:
                conn = _conn()
                try:
                    conn.execute("UPDATE trigger_fires SET action_ref = ? WHERE id = ?", (str(ref)[:120], fid))
                    conn.commit()
                finally:
                    conn.close()
        except Exception:  # noqa: BLE001
            log.exception("trigger action failed for %s", rule["id"])
            conn = _conn()
            try:
                conn.execute("UPDATE trigger_fires SET outcome = 'error' WHERE id = ?", (fid,))
                conn.commit()
            finally:
                conn.close()
            return "error"
        return "fired"

    # ---- actions
    def _act(self, rule: dict, *, taint: str, depth: int, summary: dict) -> str:
        a = rule["action"]
        if a["type"] in ("notify", "add_to_digest"):
            return self._do_notify(rule, a, taint, summary)
        if a["type"] == "run_goal":
            return self._do_goal(rule, taint, depth)
        return self._do_episode(rule, a, taint, depth)

    def _do_notify(self, rule: dict, a: dict, taint: str, summary: dict) -> str:
        from hub.autonomy import attention
        tainted = taint != "none"
        sev = a.get("severity", "info")
        if tainted and sev == "critical":
            sev = "warn"      # decision 6: tainted sources cannot be loud
        body = a.get("text") or sources.clean(summary.get("detail") or summary.get("title") or "", 160)
        nudge = attention.Nudge(
            title=a.get("title") or rule["name"], body=body, kind="trigger", key=f"trigger:{rule['id']}",
            severity=sev, tier="digest" if a["type"] == "add_to_digest" else a.get("tier", "card"),
            tainted=tainted, critical=False, safety_critical=False, source="trigger",
            why=f"rule {rule['name']!r} matched {rule['source']}")
        (self._notify or attention.submit)(nudge)
        return "nudge"

    def _do_goal(self, rule: dict, taint: str, depth: int) -> str:
        from hub.autonomy import goals
        tpl = rule["goal_template"] or {}
        g = goals.create(tpl["title"], tpl.get("spec", ""), origin="trigger", initiator="iris", taint=taint,
                         budget=tpl.get("budget"), actor="iris",
                         provenance={"via": "trigger", "rule_id": rule["id"], "chain_depth": depth + 1})
        # Active only when the owner-enabled, user-created rule AND the event are both untainted (design 5.7);
        # everything else stays ``proposed`` and needs a human accept.
        if rule["status"] == "enabled" and rule["origin"] == "user" and rule["taint"] == "none" and taint == "none":
            goals.transition(g["id"], "active", actor="system", reason=f"rule {rule['id']} (owner-enabled, untainted)")
        return g["id"]

    def _do_episode(self, rule: dict, a: dict, taint: str, depth: int) -> str:
        if self._paused():
            return ""
        runner = self._run_episode or _default_episode
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            raise TriggerError("start_episode needs a running event loop") from None
        self.episodes_started += 1
        task = loop.create_task(_maybe(runner(rule, a, taint, depth)))
        self._tasks.add(task)
        task.add_done_callback(self._episode_done)
        return "episode"

    def _episode_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("trigger episode failed: %r", task.exception())

    def cancel_episodes(self) -> int:
        """Kill switch: cancel in-flight episodes (I5)."""
        n = 0
        for t in list(self._tasks):
            if not t.done():
                t.cancel()
                n += 1
        return n

    async def wait_episodes(self, timeout: float = 10.0) -> None:
        pending = [t for t in self._tasks if not t.done()]
        if pending:
            await asyncio.wait(pending, timeout=timeout)

    # ---- inputs
    def handle_event(self, topic: str, payload: Any) -> list[tuple[str, str]]:
        """Evaluate one bus event. Returns [(rule_id, outcome)]. Never raises."""
        out: list[tuple[str, str]] = []
        try:
            ev = _event_view(topic, payload)
            now = _local_now()
            depth = _depth_of(topic, ev, payload)
            event_id = ev["key"] or ev["kind"] or topic
            for rule in list_rules("enabled"):
                if (rule["source"] == "device" and "sustain_s" in rule["limits"] and topic == "signals"
                        and ev["kind"] == "device.connected"):
                    self._pending.pop((rule["id"], str(ev["data"].get("device") or "")), None)   # came back in time
                    continue
                if rule["source"] == "time" or not _match_event(rule, ev):
                    continue
                src = rule["source"]
                taint = _event_taint(src, ev)
                if src == "threshold":
                    if not self._threshold_step(rule, ev, now, taint, depth, event_id, out):
                        continue
                    continue
                if src == "device" and "sustain_s" in rule["limits"]:
                    self._sustain_step(rule, ev, now, taint, depth, event_id, out)
                    continue
                out.append((rule["id"], self._consider(rule, event_id=event_id, source=src, depth=depth, ev_taint=taint,
                                                       now=now, summary={"detail": ev["data"].get("name") or ev["key"],
                                                                         "title": ev["kind"]})))
        except Exception:  # noqa: BLE001 - a bad event must not stop the loop
            log.exception("trigger event handling failed")
        return out

    def _threshold_step(self, rule: dict, ev: dict, now: datetime, taint: str, depth: int, event_id: str,
                        out: list) -> bool:
        th = rule["threshold"]
        value = float(ev["data"]["value"])
        key = str(ev["data"].get("device") or "")
        met = _OPS[th["op"]](value, float(th["value"]))
        h = float(th["hysteresis"])
        rearmed = (value >= th["value"] + h) if th["op"] in ("<", "<=") else (value <= th["value"] - h)
        conn = _conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            st = conn.execute("SELECT armed, above_since FROM threshold_state WHERE rule_id = ? AND key = ?",
                              (rule["id"], key)).fetchone()
            armed, since = (st["armed"], st["above_since"]) if st else (1, None)
            fire = False
            if armed:
                if met:
                    since = since or _ts(now)
                    if (now - datetime.fromisoformat(since)).total_seconds() >= float(th["sustain_s"]):
                        fire, armed, since = True, 0, None
                else:
                    since = None
            elif rearmed:
                armed, since = 1, None
            conn.execute("INSERT INTO threshold_state (rule_id, key, armed, last_value, above_since) VALUES (?,?,?,?,?) "
                         "ON CONFLICT(rule_id, key) DO UPDATE SET armed=excluded.armed, last_value=excluded.last_value, "
                         "above_since=excluded.above_since", (rule["id"], key, armed, value, since))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        if fire:
            out.append((rule["id"], self._consider(rule, event_id=f"{event_id}={value:g}", source="threshold", depth=depth,
                                                   ev_taint=taint, now=now,
                                                   summary={"title": th["metric"], "detail": f"{th['metric']} {value:g}"})))
        return fire

    def _sustain_step(self, rule: dict, ev: dict, now: datetime, taint: str, depth: int, event_id: str, out: list) -> None:
        dev = str(ev["data"].get("device") or "")
        k = (rule["id"], dev)
        if ev["data"].get("op") == "disconnected":
            self._pending.setdefault(k, (now.timestamp() + rule["limits"]["sustain_s"],
                                         {"taint": taint, "depth": depth, "event_id": event_id,
                                          "detail": dev}))
        elif ev["data"].get("op") == "connected":
            self._pending.pop(k, None)

    def tick(self, now: datetime | None = None) -> list[tuple[str, str]]:
        """Time rules (cron / at), sustained-disconnect rules. Call about once a second."""
        out: list[tuple[str, str]] = []
        try:
            now = now or _local_now()
            minute = now.replace(second=0, microsecond=0, tzinfo=None)
            first, last = self._last_minute is None, self._last_minute
            self._last_minute = minute if (last is None or minute > last) else last
            enabled = self._enabled_rules(now)
            if first:
                minutes = [minute]
            elif minute > last:
                n = min(int((minute - last).total_seconds() // 60), BACKFILL_MINUTES)
                minutes = [minute - timedelta(minutes=i) for i in range(n - 1, -1, -1)]
            else:
                minutes = []
            for rule in enabled:
                if rule["source"] != "time":
                    continue
                if rule["cron"] and len(rule["cron"].split()) == 5:
                    parsed = parse_cron(rule["cron"])
                    for m in minutes:
                        if cron_matches(parsed, m):
                            fire_now = now.replace(year=m.year, month=m.month, day=m.day, hour=m.hour, minute=m.minute) \
                                if m != minute else now
                            out.append((rule["id"], self._consider(
                                rule, event_id=f"cron:{m.isoformat(timespec='minutes')}", source="time", depth=0,
                                ev_taint="none", now=fire_now, summary={"title": rule["name"]})))
                elif rule["cron"] and not rule["last_fired_at"]:
                    at = datetime.fromisoformat(rule["cron"])
                    if at.tzinfo is None:
                        at = at.replace(tzinfo=now.tzinfo)
                    if now >= at:
                        res = self._consider(rule, event_id=f"at:{rule['cron']}", source="time", depth=0, ev_taint="none",
                                             now=now, summary={"title": rule["name"]})
                        out.append((rule["id"], res))
                        if res in ("fired", "error"):
                            set_status(rule["id"], "disabled", actor="system", reason="one-shot done")
            by_id = {r["id"]: r for r in enabled}
            for (rid, dev), (due, meta) in list(self._pending.items()):
                rule = by_id.get(rid)
                if rule is None:
                    del self._pending[(rid, dev)]
                elif now.timestamp() >= due:
                    del self._pending[(rid, dev)]
                    out.append((rid, self._consider(rule, event_id=meta["event_id"], source="device", depth=meta["depth"],
                                                    ev_taint=meta["taint"], now=now, summary={"detail": dev})))
            if self._pending and self._paused():
                self._pending.clear()
        except Exception:  # noqa: BLE001
            log.exception("trigger tick failed")
        return out

    def _enabled_rules(self, now: datetime) -> list[dict]:
        """The enabled rules, from a snapshot that is re-read when a rule was written, the database changed, or
        RESCAN_S passed (so an idle tick costs no database work)."""
        key = (_RULES_REV, str(memory._db_path()))
        ts = now.timestamp()
        snap = getattr(self, "_snap", None)
        if snap is None or snap[0] != key or ts - snap[1] >= RESCAN_S or ts < snap[1]:
            snap = (key, ts, list_rules("enabled"))
            self._snap = snap
        return snap[2]


async def _maybe(res: Any) -> Any:
    return await res if asyncio.iscoroutine(res) or isinstance(res, asyncio.Future) else res


async def _default_episode(rule: dict, a: dict, taint: str, depth: int) -> None:
    """One bounded, UNATTENDED run_task through the lane. The gate and approvals decide every call."""
    from hub.agent import runner, taint as agent_taint
    from hub.autonomy import attention, lane
    ctx = runner.TaskContext(
        source="proactive", initiator="trigger", attended=False, rule_id=rule["id"], approval_mode="park",
        step_budget=int(a.get("max_steps", EPISODE_STEPS)), time_budget_s=EPISODE_SECONDS, require_tool=False, learn=False,
        should_stop=killswitch.is_paused, data={"chain_depth": depth + 1, "rule_id": rule["id"]})
    if taint != "none":
        ctx.tainted = True
        ctx.taint_sources.add(agent_taint.PRIVATE if taint == "strict" else agent_taint.FILE)
    async with lane.background(owner=f"trigger:{rule['id']}"):
        with events.chain_scope(depth + 1):    # W3 audit M2: everything this episode publishes carries depth + 1
            result = await runner.run_task(a["prompt"], ctx, autonomous=True, untrusted=taint != "none")
    if getattr(result, "answer", ""):
        attention.submit(attention.Nudge(title=rule["name"], body=str(result.answer)[:400], kind="trigger",
                                         key=f"trigger:{rule['id']}", tainted=taint != "none" or bool(ctx.tainted),
                                         source="trigger"))


# ------------------------------------------------------------------------------------------------ runtime wiring

_engine: Engine | None = None


def engine() -> Engine:
    global _engine
    if _engine is None:
        _engine = Engine()
    return _engine


async def _event_loop(sub: events.Subscription, eng: Engine) -> None:
    while not sub.closed:
        topic, payload = await sub.get()
        eng.handle_event(topic, payload)


async def _tick_loop(eng: Engine) -> None:
    while True:
        await hub_clock.get().sleep(1.0)
        eng.tick()


def _start(rt: Any) -> None:
    eng = Engine()
    rt._triggers = {"engine": eng, "sub": events.subscribe(list(EVENT_TOPICS)), "tasks": [], "cb": killswitch.on_pause(eng.cancel_episodes)}
    global _engine
    _engine = eng
    loop = asyncio.get_running_loop()
    rt._triggers["tasks"] = [loop.create_task(_event_loop(rt._triggers["sub"], eng)), loop.create_task(_tick_loop(eng))]


async def _stop(rt: Any) -> None:
    st = getattr(rt, "_triggers", None)
    if not st:
        return
    killswitch.remove_callback(st["cb"])
    events.unsubscribe(st["sub"])
    for t in st["tasks"]:
        t.cancel()
    await asyncio.gather(*st["tasks"], return_exceptions=True)
    st["engine"].cancel_episodes()
    rt._triggers = None


COMPONENT = {"name": "triggers", "init_tables": init_tables, "start": _start, "stop": _stop}
