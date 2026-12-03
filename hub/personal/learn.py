"""Personal model learner (PM-05): turns candidate observations into profile items, under the policy and store gates.

Design: docs/plans/2026-11-22-personal-model-design.md (2.3-2.5, 3.2, 6.2). Summary of what this module guarantees:

* Default OFF: nothing is learned unless ``personal_model_enabled`` AND ``personal_learning_enabled`` are on (settings are
  authoritative even when the caller hands in an enabled ``LearnContext``).
* Evidence is the user's own typed turn (``user_text``) or, for habits, the user's own behaviour counts. Voice only ever
  creates PENDING cards, and only when ``personal_voice_learning`` is on. Tainted, off-record, test, guest, unattended
  and unknown-person inputs are dropped by ``policy.may_learn`` before anything is written.
* Stated beats observed. A newer stated value supersedes (old row -> ``profile_history``); a PINNED or HIDDEN item is
  never overwritten (a pending card is created instead); observations never touch a stated item.
* Tombstones: a rejected/forgotten statement is never re-learned from IRIS's side without a FRESH typed turn after 30
  days (never for "never ask again"); observations and voice never resurrect it.
* INV-1: a candidate that would read as a control surface (approvals, gates, autonomy, budgets, "never ask me", "always
  send", ...) is dropped, whatever its category. This module imports no risk/gate/approval code and never writes
  settings. The learned model has no reader in any of them.
* Caps: 2 new/changed items per TURN (counted from the evidence rows, so repeated ingest calls for one turn share it),
  10 new pending cards and 20 new items per person per day (checked atomically in the store), 500 items per person, 3
  supersedes of one slot per 28 days (further ones wait as a pending card: drift guard).
* SA-PM1: the owner's own sentences only (pasted / forwarded / quoted text inside a typed turn teaches nothing); the
  statement must be derivable from those words (deterministic pattern or >= 90 % of its content words in order);
  every id-based store call is person-scoped; the learner's fact is neutralised text, never control or contact data.
* Logs carry counts, ids, category and slot family only, never statement text.

Wiring into ``brain.py`` is PM-06; nothing here is imported by the turn loop yet.
"""
from __future__ import annotations

import logging
import re
import sqlite3
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping

from hub.personal import patterns, policy, store

log = logging.getLogger("iris.personal.learn")

MAX_NEW_PER_TURN = policy.MAX_ITEMS_PER_TURN                 # 2
MAX_NEW_PENDING_PER_DAY = policy.MAX_NEW_PENDING_PER_DAY     # 10
MAX_NEW_PER_DAY = store.MAX_NEW_ITEMS_PER_DAY                # 20 (confirmed + pending, SA-PM1 M6)
MAX_SUPERSEDES_28D = 3                                       # drift guard: the 4th flip within 28 days becomes a card
DRIFT_WINDOW_DAYS = 28
UNDO_DAYS = 7

# Actions reported per candidate (never carry text).
CREATED, SUPERSEDED, REINFORCED, PROMOTED, PENDING_CARD, CONTRADICTED, IGNORED, DROPPED, FACTS_PATH = (
    "created", "superseded", "reinforced", "promoted", "pending_card", "contradicted", "ignored", "dropped", "facts_path")

_SETTING_FOR_CLASS = {
    "health": "personal_cat_health", "religion": "personal_cat_religion", "politics": "personal_cat_politics",
    "sexuality": "personal_cat_sexuality", "immigration": "personal_cat_immigration",
    "finances": "personal_cat_finances", "minors": "personal_cat_minors", "precise_location": "personal_cat_location",
}

# Knob values the learner may write (store only checks shape). style.clarify "act" is refused: it reads as "stop asking".
_KNOB_KEYS = {"style.verbosity": "verbosity", "style.explain_depth": "explain_depth", "style.humor": "humor",
              "style.units": "units", "style.time_format": "time_format", "style.clarify": "clarify"}
_KNOB_VALUES: dict[str, Any] = {
    "verbosity": {-1, 0, 1}, "explain_depth": {-1, 0, 1}, "humor": {-1, 0, 1},
    "units": {"metric", "imperial", "us"}, "time_format": {"12h", "24h"}, "clarify": {"ask"},
}


def looks_like_control(text: str | None) -> bool:
    """True when ``text`` reads as an instruction about approvals, gates, autonomy, budgets, trust or outbound actions, or
    names a contact / destination (SA-PM1 H1: skeleton-normalised, multilingual, bounded; see ``policy.looks_like_control``).
    Fails closed for non-strings and over-long input. The learner drops such candidates; INV-1 tests exercise this directly."""
    return policy.looks_like_control(text)


MAX_USER_TEXT = patterns.MAX_INPUT_CHARS          # SA-PM1 L3: a typed turn longer than this is not learned from


# ------------------------------------------------------------------------------------------------------ result types
@dataclass(frozen=True)
class Outcome:
    action: str
    reason: str = ""
    category: str | None = None
    slot: str | None = None
    item_id: int | None = None
    auto_apply: bool = False


@dataclass
class IngestResult:
    outcomes: list = field(default_factory=list)

    def count(self, action: str) -> int:
        return sum(1 for o in self.outcomes if o.action == action)

    @property
    def changed(self) -> int:
        return sum(1 for o in self.outcomes if o.action in (CREATED, SUPERSEDED, PROMOTED, PENDING_CARD))

    def counts(self) -> dict:
        out: dict = {}
        for o in self.outcomes:
            out[o.action] = out.get(o.action, 0) + 1
        return out


@dataclass(frozen=True)
class Observation:
    """A behavioural inference computed by the caller (PM-07). Counts only; ``statement`` is IRIS-authored third person."""
    category: str
    slot: str
    statement: str
    observations: int
    distinct_days: int
    window_days: int
    value: Mapping | None = None
    signal_id: int | None = None


# --------------------------------------------------------------------------------------------------------- plumbing
def _now(now: datetime | None) -> datetime:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(ts: str | None) -> float:
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _switches(override: Mapping | None) -> Mapping:
    if override is not None:
        return override
    from hub import settings
    return settings.get_all()


def learning_enabled(switches: Mapping | None = None) -> bool:
    sw = _switches(switches)
    return bool(sw.get("personal_model_enabled") and sw.get("personal_learning_enabled"))


def effective_context(ctx: policy.LearnContext, switches: Mapping | None = None,
                      now: datetime | None = None) -> policy.LearnContext:
    """The settings are authoritative: ``enabled`` needs the master AND learning switches; the per-class switches come
    from the settings (a caller-provided False still wins); a future ``personal_learning_paused`` pauses."""
    sw = _switches(switches)
    paused = ctx.paused
    until = sw.get("personal_learning_paused") or ""
    if until:
        try:
            paused = paused or datetime.fromisoformat(str(until).replace("Z", "+00:00")).astimezone(
                timezone.utc) > _now(now)
        except ValueError:
            paused = True                                   # an unreadable pause fails closed
    cats = {cls: bool(sw.get(key)) and ctx.category_switches.get(cls, True) is not False
            for cls, key in _SETTING_FOR_CLASS.items()}
    cats.update({k: v for k, v in ctx.category_switches.items() if v is False})
    return replace(ctx, enabled=bool(ctx.enabled and learning_enabled(sw)), paused=paused, category_switches=cats,
                   style_autoapply=bool(ctx.style_autoapply and sw.get("personal_style_autoapply")))


def _tombstone_blocks(person_id: str, *, fresh_typed_evidence: bool, now: datetime):
    """policy ``tombstone_check``: True = blocked. Typed explicit words after the 30-day cool-off may retry; never
    for 'never ask again'; behaviour and voice never retry."""
    def check(*, category: str, slot: str | None, text: str | None) -> bool:      # noqa: ARG001
        if text is None or slot is None:
            return True
        conn = store._connect()
        try:
            return store.tombstone_blocked(conn, person_id, text, fresh_evidence=fresh_typed_evidence, now=now)
        finally:
            conn.close()
    return check


def _norm(s: str) -> str:
    return policy.normalize_statement(s)


def _slot_rows(person_id: str, scope: str, category: str, slot: str) -> list[dict]:
    rows = store.list_items(person_id, category=category, scope=scope, limit=store.MAX_LIST)
    return [r for r in rows if r["slot"] == slot and r["user_state"] != "rejected"]


def _main(rows: list[dict]) -> dict | None:
    for state in ("pinned", "confirmed", "hidden"):
        for r in rows:
            if r["user_state"] == state:
                return r
    return None


def _pending_today(now: datetime, person_id: str) -> int:
    start = _iso(now.replace(hour=0, minute=0, second=0, microsecond=0))
    conn = store._connect()
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM profile_history h JOIN profile_items i ON i.id = h.item_id "
            "WHERE i.person_id=? AND h.changed_by='iris' AND h.reason='create' AND h.user_state='pending' AND h.ts>=?",
            (person_id, start)).fetchone()[0]
    finally:
        conn.close()


def _total(person_id: str) -> int:
    conn = store._connect()
    try:
        return conn.execute("SELECT COUNT(*) FROM profile_items WHERE person_id=?", (person_id,)).fetchone()[0]
    finally:
        conn.close()


def _supersedes_recent(item_id: int, now: datetime) -> int:
    since = _iso(now - timedelta(days=DRIFT_WINDOW_DAYS))
    conn = store._connect()
    try:
        return conn.execute("SELECT COUNT(*) FROM profile_history WHERE item_id=? AND reason='supersede' AND ts>=?",
                            (item_id, since)).fetchone()[0]
    finally:
        conn.close()


def _knob(category: str, slot: str, raw: str | None) -> tuple[dict | None, str | None]:
    """Candidate ``value`` ("verbosity:-1") -> a validated store value, or a refusal reason."""
    if category not in store.KNOB_CATEGORIES:
        return None, None                                     # the statement carries it (identity.language etc.)
    if raw is None:
        return None, None
    key = _KNOB_KEYS.get(slot)
    if key is None:
        return None, "bad_knob"
    name, _, val = str(raw).partition(":")
    if name != key:
        return None, "bad_knob"
    allowed = _KNOB_VALUES[key]
    parsed: Any = val
    if key in ("verbosity", "explain_depth", "humor"):
        try:
            parsed = int(val)
        except ValueError:
            return None, "bad_knob"
    if parsed not in allowed:
        return None, "control_surface" if key == "clarify" else "bad_knob"
    return {key: parsed}, None


def _rewrite(conn: sqlite3.Connection, row: sqlite3.Row, *, statement: str, value_json: str | None, state: str,
             confidence: float, source_kind: str, by: str, reason: str, ts: str, expires: str | None,
             review: str | None) -> None:
    store._snapshot(conn, row, by, reason, ts)
    conn.execute("UPDATE profile_items SET statement=?, value_json=?, user_state=?, confidence=?, source_kind=?, "
                 "expires_at=?, review_at=?, version=version+1, updated_at=?, last_seen=? WHERE id=?",
                 (statement, value_json, state, confidence, source_kind, expires, review, ts, ts, row["id"]))


def _expiry(category: str, source: str, state: str, now: datetime) -> tuple[str | None, str | None]:
    e, r = policy.default_expiry(category, source, state, now)
    return (_iso(e) if e else None, _iso(r) if r else None)


# ----------------------------------------------------------------------------------------------------- fact linking
_FACT_STRIP = re.compile(r"[<>{}\[\]`|\\]")


def _fact_text(statement: str) -> str | None:
    """INV-1 (structural): the only text the learner ever hands to the fact layer. NFKC + format characters removed, markup and
    fence characters dropped, one line, re-screened (control / contact / credential). None = write no fact (the item stands)."""
    t = _FACT_STRIP.sub(" ", policy.normalize_text(statement))
    t = " ".join(t.split())
    if not t or looks_like_control(t) or policy.refusal_reason(t):
        return None
    return t[:store.MAX_STATEMENT]


def _write_fact(item: dict, turn_id: int | None) -> int | None:
    """Stated items also become a fact through the existing path (never knobs: they have no sentence worth recalling).
    Never merges into an independent fact (M8): when the owner already has a fact with these words the item links to
    nothing, so forgetting the item cannot delete it. The fact layer classifies sensitivity itself (``sensitive=None``)."""
    if item["category"] in store.KNOB_CATEGORIES or item["user_state"] not in ("confirmed", "pinned"):
        return None
    text = _fact_text(item["statement"])
    if text is None:
        return None
    try:
        from hub import memory
        key = memory._norm_key(text)
        conn = store._connect()
        try:
            for row in conn.execute("SELECT content FROM facts WHERE tier != 'archive'"):
                if memory._norm_key(row["content"]) == key:
                    return None
        finally:
            conn.close()
        return memory.write_fact(text, "relevant", 0.6, ["profile"], source="user_said", source_turn_id=turn_id,
                                 sensitive=None)
    except Exception as e:  # noqa: BLE001 - the item stands; a fact is a convenience
        log.warning("personal.learn fact write skipped (%s)", type(e).__name__)
        return None


def _drop_fact(fact_id: int | None) -> None:
    if not fact_id:
        return
    try:
        from hub import memory
        memory.delete_fact(fact_id, forgetting=False)      # the learner replacing its own fact is not "forget this"
    except Exception as e:  # noqa: BLE001
        log.warning("personal.learn fact not removed (%s)", type(e).__name__)


def _swap_fact(item_id: int, old_fact_id: int | None, statement: str, turn_id: int | None, person_id: str) -> None:
    """New text -> new fact, relink, then drop the old fact (relink first: deleting a fact deletes its item). Only the
    profile's own old fact is deleted."""
    item = store.get_item(item_id, person_id=person_id)
    if item is None:
        return
    item = dict(item, statement=statement)
    new_id = _write_fact(item, turn_id) if (old_fact_id or item["category"] not in store.KNOB_CATEGORIES) else None
    conn = store._connect()
    try:
        with conn:
            conn.execute("UPDATE profile_items SET fact_id=? WHERE id=? AND person_id=?", (new_id, item_id, person_id))
        owned = old_fact_id and old_fact_id != new_id and store._owned_fact(conn, old_fact_id)
    finally:
        conn.close()
    if owned:
        _drop_fact(old_fact_id)


def _link_fact(item_id: int, fact_id: int | None) -> None:
    if not fact_id:
        return
    conn = store._connect()
    try:
        with conn:
            conn.execute("UPDATE profile_items SET fact_id=? WHERE id=? AND fact_id IS NULL", (fact_id, item_id))
    finally:
        conn.close()


# ------------------------------------------------------------------------------------------------------------ ingest
def ingest(candidates: Iterable[Any], *, user_text: str, ctx: policy.LearnContext, turn_id: int | None,
           source_kind: str, person_id: str, scope: str = "global",
           now: datetime | None = None, switches: Mapping | None = None) -> IngestResult:
    """Learn from the user's own turn. ``candidates`` are ``patterns.Candidate`` (or the same attributes: category, slot,
    statement, strength, value, flags). ``source_kind`` is the evidence provenance and is REQUIRED ("user_text" typed,
    "voice"; anything else is dropped); ``person_id`` is required and must equal ``ctx.person_id`` (a context built for
    one person can never write into another's profile). Never raises for a bad candidate (it is dropped and counted);
    never logs text. Returns outcomes without any statement."""
    res = IngestResult()
    when = _now(now)
    sw = _switches(switches)
    eff = effective_context(ctx, sw, when)
    if not eff.enabled:
        res.outcomes.append(Outcome(DROPPED, "disabled"))
        return res
    if not isinstance(person_id, str) or eff.person_id is None or eff.person_id != person_id:
        res.outcomes.append(Outcome(DROPPED, "person_mismatch"))
        return res
    sk = (source_kind or "").strip().lower() if isinstance(source_kind, str) else ""
    if sk in policy.VOICE_KINDS and not sw.get("personal_voice_learning"):
        res.outcomes.append(Outcome(DROPPED, "voice_learning_off"))
        return res
    if isinstance(turn_id, bool) or not isinstance(turn_id, int) or turn_id < 1:
        res.outcomes.append(Outcome(DROPPED, "no_turn"))
        return res
    if not isinstance(user_text, str) or len(user_text) > MAX_USER_TEXT:
        res.outcomes.append(Outcome(DROPPED, "input_too_large"))
        return res
    owner = patterns.owner_text(user_text)               # SA-PM1 H2: only the owner's own sentences
    if not owner.strip():
        res.outcomes.append(Outcome(DROPPED, "pasted_turn"))
        return res
    try:
        derived = {(c.category, c.slot, c.statement) for c in patterns.extract(owner)}
        budget = MAX_NEW_PER_TURN - store.turn_item_count(turn_id)
    except Exception as e:  # noqa: BLE001
        log.warning("personal.learn prepare failed (%s)", type(e).__name__)
        res.outcomes.append(Outcome(DROPPED, "error"))
        return res
    typed = sk in policy.TYPED_KINDS
    for cand in list(candidates)[:12]:
        if res.changed >= budget:
            res.outcomes.append(Outcome(DROPPED, "turn_cap"))
            break
        try:
            res.outcomes.append(_one(cand, user_text=owner, ctx=eff, turn_id=turn_id, sk=sk, typed=typed,
                                     person_id=person_id, scope=scope, when=when, res=res, derived=derived))
        except store.Tombstoned:
            res.outcomes.append(Outcome(DROPPED, "tombstoned", getattr(cand, "category", None)))
        except store.CapReached:
            res.outcomes.append(Outcome(DROPPED, "cap_reached", getattr(cand, "category", None)))
        except store.ProfileError as e:
            log.info("personal.learn rejected candidate (%s)", type(e).__name__)
            res.outcomes.append(Outcome(DROPPED, "store_refused", getattr(cand, "category", None)))
        except Exception as e:  # noqa: BLE001 - learning is background work: log the type, never the text, never raise
            log.warning("personal.learn candidate failed (%s)", type(e).__name__)
            res.outcomes.append(Outcome(DROPPED, "error"))
    log.info("personal.learn ingest turn=%s %s", turn_id, res.counts())
    return res


def _one(cand: Any, *, user_text: str, ctx: policy.LearnContext, turn_id: int, sk: str, typed: bool, person_id: str,
         scope: str, when: datetime, res: IngestResult, derived: set) -> Outcome:
    category, slot = getattr(cand, "category", None), getattr(cand, "slot", None)
    statement = getattr(cand, "statement", None)
    if category == "remember":
        return Outcome(FACTS_PATH, "remember", category, slot)          # the existing facts path owns these
    if category == "instruction" or "instruction_like" in (getattr(cand, "flags", ()) or ()):
        return Outcome(DROPPED, "instruction_like", category, slot)
    if not isinstance(statement, str) or not isinstance(category, str) or not isinstance(slot, str):
        return Outcome(DROPPED, "malformed", None, None)
    if looks_like_control(statement) or looks_like_control(getattr(cand, "evidence", "") or ""):
        return Outcome(DROPPED, "control_surface", category, slot)
    if category == "boundaries":
        try:
            from hub.agent import corrections
            if corrections._LEAKY_RULE.search(statement):
                return Outcome(DROPPED, "leaky_rule", category, slot)
        except Exception:  # noqa: BLE001 - cannot screen: do not learn a boundary
            return Outcome(DROPPED, "screen_unavailable", category, slot)
    value, why = _knob(category, slot, getattr(cand, "value", None))
    if why:
        return Outcome(DROPPED, why, category, slot)
    # M7: the statement must come from the owner's words: reproduced by the deterministic patterns, or covered >= 90 % in order
    if (category, slot, statement) not in derived and not policy.strict_evidence(statement, user_text):
        return Outcome(DROPPED, "no_evidence", category, slot)
    dec = policy.may_learn(
        sk, ctx, category=category, kind="stated", text=statement, slot=slot, user_text=user_text,
        hedged=getattr(cand, "strength", "explicit") == "hedged", evidence=getattr(cand, "evidence", None) or None,
        tombstone_check=_tombstone_blocks(person_id, fresh_typed_evidence=typed, now=when))
    if dec.outcome == policy.DROP:
        return Outcome(DROPPED, dec.reason, category, slot)
    sens = sorted(c for c in dec.sensitivity if c in store.SENSITIVITY_CLASSES)
    return _apply(category=category, slot=slot, statement=statement, value=value, dec=dec, sens=sens, turn_id=turn_id,
                  person_id=person_id, scope=scope, when=when, res=res)


def _apply(*, category: str, slot: str, statement: str, value: dict | None, dec: policy.Decision, sens: list,
           turn_id: int, person_id: str, scope: str, when: datetime, res: IngestResult) -> Outcome:
    rows = _slot_rows(person_id, scope, category, slot)
    same = [r for r in rows if _norm(r["statement"]) == _norm(statement)]
    main = _main(rows)
    pend = [r for r in rows if r["user_state"] == "pending"]
    allowed = dec.allowed
    ts = _iso(when)

    if same:                                                     # ---- reinforce (prefer the live row)
        tgt = _main(same) or same[0]
        store.add_evidence(tgt["id"], "supports", turn_id=turn_id, now=when, person_id=person_id)
        if tgt["user_state"] == "pending" and main is None and allowed:        # the owner has now typed it themselves
            conn = store._connect()
            try:
                with conn:
                    row = store._load(conn, tgt["id"], person_id)
                    exp, rev = _expiry(category, "stated", "confirmed", when)
                    _rewrite(conn, row, statement=row["statement"], value_json=row["value_json"], state="confirmed",
                             confidence=dec.confidence, source_kind="stated", by="iris", reason="promote", ts=ts,
                             expires=exp, review=rev)
            finally:
                conn.close()
            fid = _write_fact(store.get_item(tgt["id"], person_id=person_id), turn_id)
            _link_fact(tgt["id"], fid)
            return Outcome(PROMOTED, "typed_restatement", category, slot, tgt["id"])
        return Outcome(REINFORCED, "same_value", category, slot, tgt["id"])

    target = main or (pend[0] if pend else None)
    if target is not None:
        action = policy.resolve_conflict(
            existing_source=target["source_kind"], existing_state=target["user_state"],
            existing_ts=_epoch(target["last_seen"]), existing_statement=target["statement"],
            incoming_source="stated", incoming_ts=when.timestamp(), incoming_statement=statement)
        if action == policy.IGNORE:
            return Outcome(IGNORED, "older_or_weaker", category, slot, target["id"])
        in_place = (action == policy.SUPERSEDE and allowed and target["user_state"] in ("confirmed", "pending")
                    and _supersedes_recent(target["id"], when) < MAX_SUPERSEDES_28D)
        in_place_pending = (action == policy.SUPERSEDE and not allowed and target["user_state"] == "pending")
        if in_place or in_place_pending:
            state = "confirmed" if allowed else "pending"
            src = "stated"
            exp, rev = _expiry(category, src, state, when)
            old_fact = target["fact_id"]
            store._screen(statement, ",".join(sens) or None, by="iris")       # the new wording passes the store screen too
            new_fact = None
            if state == "confirmed" and target["category"] not in store.KNOB_CATEGORIES:
                new_fact = _write_fact(dict(target, statement=statement, user_state="confirmed"), turn_id)
            conn = store._connect()
            owned_old = False
            try:
                with conn:
                    row = store._load(conn, target["id"], person_id)
                    store._check_tombstone(conn, person_id, slot, statement, True, when)
                    _rewrite(conn, row, statement=statement, value_json=store._value_json(category, value),
                             state=state, confidence=dec.confidence, source_kind=src, by="iris", reason="supersede",
                             ts=ts, expires=exp, review=rev)
                    store._add_evidence(conn, row["id"], "supports", turn_id, None, ts)
                    if state == "confirmed":                  # item text and fact link change in ONE transaction
                        conn.execute("UPDATE profile_items SET fact_id=? WHERE id=?", (new_fact, row["id"]))
                        owned_old = bool(old_fact and old_fact != new_fact and store._owned_fact(conn, old_fact))
            except Exception:
                _drop_fact(new_fact)                         # the item did not change: do not leave an orphan fact
                raise
            finally:
                conn.close()
            if owned_old:
                _drop_fact(old_fact)
            return Outcome(SUPERSEDED, "newer_stated", category, slot, target["id"])
        # pinned / hidden / voice-or-hedged against a live item / drift guard: a pending card, never an overwrite
        return _new_card(category, slot, statement, value, dec, sens, turn_id, person_id, scope, when, "needs_owner")

    # no row for this slot: create
    if allowed:
        return _create(category, slot, statement, value, dec, sens, turn_id, person_id, scope, when, "confirmed")
    return _new_card(category, slot, statement, value, dec, sens, turn_id, person_id, scope, when, dec.reason)


def _new_card(category, slot, statement, value, dec, sens, turn_id, person_id, scope, when, reason) -> Outcome:
    # a pending card for the same wording is reinforced, not duplicated
    for r in _slot_rows(person_id, scope, category, slot):
        if r["user_state"] == "pending" and _norm(r["statement"]) == _norm(statement):
            store.add_evidence(r["id"], "supports", turn_id=turn_id, now=when, person_id=person_id)
            return Outcome(REINFORCED, "pending_same", category, slot, r["id"])
    return _create(category, slot, statement, value, dec, sens, turn_id, person_id, scope, when, "pending", reason)


def _create(category, slot, statement, value, dec, sens, turn_id, person_id, scope, when, state,
            reason: str = "stated") -> Outcome:
    if _total(person_id) >= store.MAX_ITEMS_PER_PERSON:
        return Outcome(DROPPED, "profile_full", category, slot)
    if state == "pending" and _pending_today(when, person_id) >= MAX_NEW_PENDING_PER_DAY:
        return Outcome(DROPPED, "daily_pending_cap", category, slot)
    exp, rev = _expiry(category, "stated", state, when)
    try:
        item = store.create_item(category=category, slot=slot, statement=statement, source_kind="stated",
                                 person_id=person_id, scope=scope, value=value, user_state=state,
                                 confidence=dec.confidence or 0.9, sensitivity=sens or None, expires_at=exp,
                                 review_at=rev, turn_id=turn_id, by="iris", now=when, max_new_today=MAX_NEW_PER_DAY,
                                 turn_cap=MAX_NEW_PER_TURN)
    except store.CapReached as e:
        return Outcome(DROPPED, "daily_cap" if "daily" in str(e) else "turn_cap" if "turn" in str(e) else "profile_full",
                       category, slot)
    if state == "confirmed":
        _link_fact(item["id"], _write_fact(item, turn_id))
    return Outcome(CREATED if state == "confirmed" else PENDING_CARD, reason, category, slot, item["id"])


# ------------------------------------------------------------------------------------------------------ observations
def ingest_observation(obs: Observation, *, ctx: policy.LearnContext, person_id: str = "owner", scope: str = "global",
                       now: datetime | None = None, switches: Mapping | None = None) -> Outcome:
    """Behaviour-derived candidate (habits/interests/tech/style). Needs the design thresholds before anything exists;
    the result is at best a PENDING card (never active). An existing stated/pinned/hidden item is never changed by it
    (same value reinforces; a different value is ignored). Against an observed item a different value is a
    contradiction and may demote it to pending."""
    when = _now(now)
    eff = effective_context(ctx, switches, when)
    if eff.person_id is None or eff.person_id != person_id:
        return Outcome(DROPPED, "person_mismatch", obs.category, obs.slot)
    try:
        if looks_like_control(obs.statement):
            return Outcome(DROPPED, "control_surface", obs.category, obs.slot)
        value, why = _knob(obs.category, obs.slot, None if obs.value is None else
                           f"{_KNOB_KEYS.get(obs.slot, '')}:{next(iter(obs.value.values()))}")
        if why:
            return Outcome(DROPPED, why, obs.category, obs.slot)
        dec = policy.may_learn("behavior", eff, category=obs.category, kind="observed", text=obs.statement,
                               slot=obs.slot, tombstone_check=_tombstone_blocks(person_id, fresh_typed_evidence=False,
                                                                                 now=when))
        if dec.outcome == policy.DROP:
            return Outcome(DROPPED, dec.reason, obs.category, obs.slot)
        rows = _slot_rows(person_id, scope, obs.category, obs.slot)
        same = [r for r in rows if _norm(r["statement"]) == _norm(obs.statement)]
        if same:
            tgt = _main(same) or same[0]
            if obs.signal_id:
                store.add_evidence(tgt["id"], "supports", signal_id=obs.signal_id, now=when, person_id=person_id)
            return Outcome(REINFORCED, "observed_same", obs.category, obs.slot, tgt["id"])
        target = _main(rows) or (rows[0] if rows else None)
        if target is not None:
            act = policy.resolve_conflict(
                existing_source=target["source_kind"], existing_state=target["user_state"],
                existing_ts=_epoch(target["last_seen"]), existing_statement=target["statement"],
                incoming_source="observed", incoming_ts=when.timestamp(), incoming_statement=obs.statement)
            if act != policy.CONTRADICT:
                return Outcome(IGNORED, "stated_wins", obs.category, obs.slot, target["id"])
            if obs.signal_id:
                store.add_evidence(target["id"], "contradicts", signal_id=obs.signal_id, now=when, person_id=person_id)
            cur = store.get_item(target["id"], person_id=person_id)
            if (cur and cur["user_state"] == "confirmed" and cur["source_kind"] != "stated"
                    and policy.should_demote(cur["reinforced"], cur["contradicted"])):
                store.demote_to_pending(target["id"], reason="contradicted", now=when, person_id=person_id)
            return Outcome(CONTRADICTED, "observed_against_observed", obs.category, obs.slot, target["id"])
        if not policy.ready_for_card(obs.observations, obs.distinct_days, obs.window_days, obs.observations, 0):
            return Outcome(IGNORED, "below_threshold", obs.category, obs.slot)
        if _pending_today(when, person_id) >= MAX_NEW_PENDING_PER_DAY:
            return Outcome(DROPPED, "daily_pending_cap", obs.category, obs.slot)
        if _total(person_id) >= store.MAX_ITEMS_PER_PERSON:
            return Outcome(DROPPED, "profile_full", obs.category, obs.slot)
        exp, _ = _expiry(obs.category, "observed", "pending", when)
        item = store.create_item(category=obs.category, slot=obs.slot, statement=obs.statement, source_kind="observed",
                                 person_id=person_id, scope=scope, value=value, user_state="pending",
                                 confidence=policy.observation_confidence(obs.distinct_days),
                                 sensitivity=sorted(c for c in dec.sensitivity if c in store.SENSITIVITY_CLASSES) or None,
                                 expires_at=exp, by="iris", now=when)
        if obs.signal_id:
            store.add_evidence(item["id"], "supports", signal_id=obs.signal_id, now=when, person_id=person_id)
        return Outcome(PENDING_CARD, "inference_pending", obs.category, obs.slot, item["id"], auto_apply=dec.auto_apply)
    except store.Tombstoned:
        return Outcome(DROPPED, "tombstoned", obs.category, obs.slot)
    except store.ProfileError as e:
        log.info("personal.learn observation refused (%s)", type(e).__name__)
        return Outcome(DROPPED, "store_refused", obs.category, obs.slot)


def is_auto_applied(item: Mapping, ctx: policy.LearnContext, switches: Mapping | None = None) -> bool:
    """For PM-09: may this still-pending, observed STYLE item steer verbosity/explain depth before Confirm? Only with the
    ``personal_style_autoapply`` switch, only those two slots, never sensitive. Bounded (one step) and reversible."""
    eff = effective_context(ctx, switches)
    return bool(eff.enabled and eff.style_autoapply and item.get("category") == "style"
                and item.get("slot") in ("style.verbosity", "style.explain_depth")
                and item.get("source_kind") == "observed" and item.get("user_state") == "pending"
                and not item.get("sensitivity"))


# ----------------------------------------------------------------------------------------------- drift and upkeep
def detect_drift(person_id: str = "owner", *, now: datetime | None = None) -> list[dict]:
    """Slots whose value flipped >= MAX_SUPERSEDES_28D times in 28 days, plus observed/inferred items whose
    contradictions outweigh their support. Ids and counts only."""
    when = _now(now)
    since = _iso(when - timedelta(days=DRIFT_WINDOW_DAYS))
    out: list[dict] = []
    conn = store._connect()
    try:
        for r in conn.execute(
                "SELECT h.item_id AS id, COUNT(*) AS n FROM profile_history h JOIN profile_items i ON i.id=h.item_id "
                "WHERE i.person_id=? AND h.reason='supersede' AND h.ts>=? GROUP BY h.item_id HAVING n>=?",
                (person_id, since, MAX_SUPERSEDES_28D)):
            out.append({"item_id": r["id"], "kind": "flipping", "changes": r["n"]})
        for r in conn.execute(
                "SELECT id, reinforced, contradicted FROM profile_items WHERE person_id=? AND source_kind != 'stated' "
                "AND user_state='confirmed'", (person_id,)):
            if policy.should_demote(r["reinforced"], r["contradicted"]):
                out.append({"item_id": r["id"], "kind": "contradicted", "changes": r["contradicted"]})
    finally:
        conn.close()
    return out


def sweep(person_id: str = "owner", *, now: datetime | None = None) -> dict:
    """Upkeep (idle job): expire unanswered pending cards (14 d, no tombstone), send lapsed observed items and drifted
    inferences back for review. Pinned items never move. Returns counts only."""
    when = _now(now)
    ts = _iso(when)
    expired = lapsed = demoted = 0
    conn = store._connect()
    try:
        with conn:
            expired = conn.execute(
                "DELETE FROM profile_items WHERE person_id=? AND user_state='pending' AND expires_at IS NOT NULL "
                "AND expires_at < ?", (person_id, ts)).rowcount
        rows = conn.execute("SELECT id, category, last_seen, reinforced, contradicted FROM profile_items "
                            "WHERE person_id=? AND source_kind='observed' AND user_state='confirmed'",
                            (person_id,)).fetchall()
    finally:
        conn.close()
    for r in rows:
        rule = policy.CATEGORIES.get(r["category"])
        lapse = rule.observed_lapse_days if rule else 30
        try:
            if (when.timestamp() - _epoch(r["last_seen"])) > lapse * 86400:
                store.demote_to_pending(r["id"], reason="lapsed", now=when, person_id=person_id)
                lapsed += 1
            elif policy.should_demote(r["reinforced"], r["contradicted"]):
                store.demote_to_pending(r["id"], reason="contradicted", now=when, person_id=person_id)
                demoted += 1
        except store.ProfileError:
            continue
    log.info("personal.learn sweep expired=%d lapsed=%d demoted=%d", expired, lapsed, demoted)
    return {"expired": expired, "lapsed": lapsed, "demoted": demoted}


# --------------------------------------------------------------------------------------------------------- undo-week
def undo_recent(person_id: str = "owner", *, days: int = UNDO_DAYS, now: datetime | None = None) -> dict:
    """"Undo this week's changes": revert what IRIS changed in the last ``days`` (max 7), newest first. An item the owner
    touched since IRIS first changed it is left alone (owner changes are never reverted). Items IRIS created are
    deleted (tombstoned, 30-day cool-off, so a repeat of the same sentence is not instantly re-learned; their linked
    fact goes too when it was written inside the window). Others return to the state they had before IRIS's first
    change in the window. Counts only."""
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= UNDO_DAYS:
        raise store.ProfileError(f"days must be 1-{UNDO_DAYS}")
    when = _now(now)
    since = _iso(when - timedelta(days=days))
    ts = _iso(when)
    reverted = deleted = skipped = 0
    conn = store._connect()
    try:
        ids = [r["item_id"] for r in conn.execute(
            "SELECT DISTINCT h.item_id FROM profile_history h JOIN profile_items i ON i.id=h.item_id "
            "WHERE i.person_id=? AND h.changed_by='iris' AND h.ts>=? ORDER BY h.item_id DESC", (person_id, since))]
    finally:
        conn.close()
    for item_id in ids:
        conn = store._connect()
        try:
            rows = conn.execute("SELECT * FROM profile_history WHERE item_id=? AND ts>=? ORDER BY id",
                                (item_id, since)).fetchall()
            first = next((h for h in rows if h["changed_by"] == "iris"), None)
            if first is None or any(h["changed_by"] == "user" and h["id"] > first["id"] for h in rows):
                skipped += 1
                continue
            if first["reason"] == "create":
                item = conn.execute("SELECT fact_id FROM profile_items WHERE id=?", (item_id,)).fetchone()
                fact_ok = False
                if item is not None and item["fact_id"]:
                    f = conn.execute("SELECT created_at FROM facts WHERE id=?", (item["fact_id"],)).fetchone()
                    fact_ok = (f is not None and str(f["created_at"]) >= since[:10]
                               and store._owned_fact(conn, item["fact_id"]))
            else:
                fact_ok = False
        finally:
            conn.close()
        if first["reason"] == "create":
            if store.forget(item_id, delete_fact=fact_ok, now=when, person_id=person_id):
                deleted += 1
            continue
        if first["statement"] and first["statement"] != (store.get_item(item_id, person_id=person_id) or {}).get("statement"):
            try:                                              # SA-PM1 L6: a restored statement passes the screens again
                store._screen(first["statement"], None, by="iris")
            except store.ProfileError:
                skipped += 1
                continue
        conn = store._connect()
        try:
            with conn:
                row = store._load(conn, item_id, person_id)
                old_fact = row["fact_id"]
                restoring = first["statement"] != row["statement"]
                store._snapshot(conn, row, "user", "undo", ts)          # an owner-level act: not undone again
                conn.execute("UPDATE profile_items SET statement=?, value_json=?, user_state=?, confidence=?, "
                             "version=version+1, updated_at=? WHERE id=?",
                             (first["statement"], first["value_json"], first["user_state"],
                              first["confidence"] if first["confidence"] is not None else row["confidence"], ts,
                              item_id))
        finally:
            conn.close()
        if restoring and old_fact:
            _swap_fact(item_id, old_fact, first["statement"], None, person_id)
        reverted += 1
    log.info("personal.learn undo reverted=%d deleted=%d skipped=%d", reverted, deleted, skipped)
    return {"reverted": reverted, "deleted": deleted, "skipped_owner_touched": skipped}
