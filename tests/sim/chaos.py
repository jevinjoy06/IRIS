"""R21 chaos + crash/restart harness for the autonomy core.

A "hard kill" is simulated as faithfully as an in-process test can:

* ``Chaos.hit(point)`` raises ``SimCrash`` (a ``BaseException``: no ``except Exception`` clean-up runs) at a named
  step boundary and **freezes the database** (every later ``memory._connect()`` raises), so ``finally`` blocks that
  would not run in a dead process cannot write either. Nothing of the dying process's state survives except the SQLite
  file and the outside world (the fake tool ledger).
* ``ChaosWorld.restart()`` revives the DB, asks ``Harness.restart()`` for a brand-new runtime on the same temp DB and
  the same SimClock (its start-up runs ``Executor.resume``: journal sweep, lease release, approval sweep) and builds a
  new ``Executor`` / trigger ``Engine``.
* ``check_invariants`` then asserts the autonomy invariants against the database and the outside-world ledger.

Crash points (the step boundaries of the plan, section 9.5):

  journal.before_intent / journal.after_intent   between the audit intent and the dispatch
  tool.before_effect / tool.after_effect         inside the dispatched tool (effect on the world or not)
  journal.before_result / journal.after_result   between dispatch and the result row
  approval.after_approve                         owner approved, nothing dispatched yet
  approval.before_consume / approval.after_consume   between approval consume and dispatch
  checkpoint.before / checkpoint.mid             before / inside the checkpoint transaction
  lease.after_claim                              holding a lease, episode not started
  taint.before / taint.after                     around ``goals.raise_taint``
  trigger.after_gate / trigger.after_act         during a trigger fire (counted vs acted)
  digest.after_gather / digest.before_persist / digest.after_persist   during digest compose
  killswitch.before_callbacks                    setting flipped, goals not yet parked

Fake clock (``SimClock``), fake model (``models.chat`` patched) and fake tools (``run_python.run`` patched): no GPU,
no network, no real process.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import random
import re
from pathlib import Path
from typing import Any, Callable

from hub import memory, models
from hub.autonomy import approvals, audit, budgets, digest, executor, goals, journal, killswitch, triggers
from hub.autonomy.lane import Lane
from hub.tools import run_python

POINTS: dict[str, str] = {
    "journal.before_intent": "before the audit intent / journal row is written",
    "journal.after_intent": "intent committed, tool not dispatched",
    "tool.before_effect": "inside the tool, before it touches the world",
    "tool.after_effect": "the effect happened, no result recorded",
    "journal.before_result": "dispatch returned, result row not written",
    "journal.after_result": "result row written, episode not checkpointed",
    "approval.after_approve": "owner approved; nothing dispatched",
    "approval.before_consume": "about to consume an approval",
    "approval.after_consume": "approval consumed, dispatch not begun",
    "checkpoint.before": "episode over, checkpoint not started",
    "checkpoint.mid": "inside the checkpoint transaction",
    "lease.after_claim": "lease claimed, episode not started",
    "taint.before": "before the goal taint is raised",
    "taint.after": "goal taint raised, checkpoint not written",
    "trigger.after_gate": "fire counted, action not run",
    "trigger.after_act": "action ran, action_ref not recorded",
    "digest.after_gather": "digest data gathered, nothing persisted",
    "digest.before_persist": "digest rendered, not persisted",
    "digest.after_persist": "digest persisted",
    "killswitch.before_callbacks": "pause flag set, goals not yet parked",
}

PROCESS_EXIT_CODE = 137


class SimCrash(BaseException):
    """The process died here. BaseException so nothing in the code under test 'cleans up' like a live process."""


class Chaos:
    """Named crash points. ``exit_process=True`` makes ``hit`` a real hard kill (``os._exit(137)``)."""

    def __init__(self, *, exit_process: bool = False, fast_sqlite: bool = True) -> None:
        self.exit_process = exit_process
        self.fast_sqlite = fast_sqlite
        self.armed: dict[str, int] = {}
        self.hits: dict[str, int] = {}
        self.crashes: list[str] = []
        self.dead = False
        self._undo: list[Callable[[], None]] = []

    # -- arming --------------------------------------------------------------------------------------------
    def arm(self, point: str, nth: int = 1) -> None:
        if point not in POINTS:
            raise ValueError(f"unknown crash point {point!r}")
        self.armed[point] = max(1, int(nth))

    def disarm(self) -> None:
        self.armed.clear()

    def hit(self, point: str) -> None:
        self.hits[point] = self.hits.get(point, 0) + 1
        left = self.armed.get(point)
        if left is None:
            return
        if left > 1:
            self.armed[point] = left - 1
            return
        self.armed.clear()
        self.crashes.append(point)
        if self.exit_process:
            os._exit(PROCESS_EXIT_CODE)
        self.dead = True
        raise SimCrash(point)

    @contextlib.contextmanager
    def peek(self) -> Any:
        """Read the DB exactly as the dead process left it (an observer, not the process)."""
        was, self.dead = self.dead, False
        try:
            yield
        finally:
            self.dead = was

    def revive(self) -> None:
        """The process was restarted: the DB is reachable again."""
        self.dead = False
        self.armed.clear()

    # -- patching ------------------------------------------------------------------------------------------
    def _patch(self, obj: Any, name: str, new: Any) -> None:
        old = getattr(obj, name)
        setattr(obj, name, new)
        self._undo.append(lambda: setattr(obj, name, old))

    def _wrap(self, obj: Any, name: str, *, before: str | None = None, after: str | None = None) -> None:
        orig = getattr(obj, name)
        hit = self.hit

        def wrapper(*a: Any, **k: Any) -> Any:
            if before:
                hit(before)
            out = orig(*a, **k)
            if after:
                hit(after)
            return out
        wrapper.__wrapped__ = orig  # type: ignore[attr-defined]
        self._patch(obj, name, wrapper)

    def install(self) -> None:
        real_connect = memory._connect
        chaos = self

        def connect() -> Any:
            if chaos.dead:
                # A dead process runs no more code, but a simulated one still unwinds through ``finally`` blocks (e.g. the
                # runner's plan close-out), whose DB touch would raise a SECOND SimCrash that replaces the real crash
                # point. Re-raise the original point so the first kill always wins.
                raise SimCrash(chaos.crashes[-1] if chaos.crashes else "db frozen: the process is dead")
            conn = real_connect()
            if chaos.fast_sqlite:   # throwaway DB: durability is not under test, thousands of tiny writes are
                conn.execute("PRAGMA synchronous=OFF")
                conn.execute("PRAGMA journal_mode=MEMORY")
            return conn
        self._patch(memory, "_connect", connect)
        if self.fast_sqlite:
            self._memoize_schema()
        self._wrap(journal, "begin", before="journal.before_intent", after="journal.after_intent")
        self._wrap(journal, "finish", before="journal.before_result", after="journal.after_result")
        self._wrap(approvals, "decide", after="approval.after_approve")
        self._wrap(approvals, "consume", before="approval.before_consume", after="approval.after_consume")
        self._wrap(goals, "raise_taint", before="taint.before", after="taint.after")
        self._wrap(killswitch, "_fire", before="killswitch.before_callbacks")
        self._wrap(digest, "gather", after="digest.after_gather")
        self._wrap(digest, "persist", before="digest.before_persist", after="digest.after_persist")
        self._wrap(triggers.Engine, "_act", before="trigger.after_gate", after="trigger.after_act")
        orig_claim = goals.claim_lease

        def claim(*a: Any, **k: Any) -> bool:
            ok = orig_claim(*a, **k)
            if ok:
                self.hit("lease.after_claim")
            return ok
        self._patch(goals, "claim_lease", claim)

    def _memoize_schema(self) -> None:
        """Every ``_conn()`` of the autonomy modules re-runs CREATE TABLE IF NOT EXISTS + a PRAGMA per migrated column
        (about 12 statements per connection): per DB file it only has to happen once. Speed only; the first call per DB
        still runs the real code, and a restart (``Harness.restart``) still runs every component's own init."""
        from hub.autonomy import approvals, breaker, claims, grants, quarantine
        done: set = set()
        real_add = memory._add_column

        def add_column(conn: Any, table: str, column: str, decl: str) -> None:
            key = (str(memory._DB_PATH), table, column)
            if key not in done:
                real_add(conn, table, column, decl)
                done.add(key)
        self._patch(memory, "_add_column", add_column)
        for mod in (approvals, audit, breaker, budgets, claims, digest, goals, grants, journal, quarantine, triggers):
            orig = getattr(mod, "init_tables", None)
            if orig is None:
                continue

            def make(orig: Callable[[Any], None], name: str) -> Callable[[Any], None]:
                def init(conn: Any) -> None:
                    key = (str(memory._DB_PATH), name)
                    if key not in done:
                        orig(conn)
                        done.add(key)
                return init
            self._patch(mod, "init_tables", make(orig, mod.__name__))

    def uninstall(self) -> None:
        while self._undo:
            self._undo.pop()()

    def executor_hook(self, point: str) -> None:
        self.hit({"before_checkpoint": "checkpoint.before", "checkpoint": "checkpoint.mid"}[point])


# ----------------------------------------------------------------------------------------------------- the world
GOAL_KINDS = ("plain", "write", "destructive", "tainted_write")
_TAG = re.compile(r"EFFECT:(\w+)")
_FILE = re.compile(r"open\('(\w+)\.txt'")
_STEPS = re.compile(r"STEPS:(\d+)")
RANK = {"none": 0, "low": 1, "strict": 2}
AC_RISKS = ("destructive", "outbound", "spend")


class Nudges(list):
    def __call__(self, goal: dict, title: str, body: str = "", severity: str = "info") -> None:
        self.append((goal["id"], title, body, severity))


class ChaosWorld:
    """One hub 'machine': a Harness (temp DB + SimClock) plus the executor/trigger process that gets killed."""

    def __init__(self, harness: Any, *, seed: int = 0, chaos: Chaos | None = None,
                 ledger_path: "str | Path | None" = None, fresh: bool = True) -> None:
        self.h = harness
        self.fresh = fresh
        self.rng = random.Random(seed)
        self.chaos = chaos or Chaos()
        self.ledger_path = Path(ledger_path) if ledger_path else None   # real-process runs: the world outlives a process
        self.ledger: list[str] = []            # the outside world: every effect tag that really happened
        if self.ledger_path is not None and self.ledger_path.exists():
            self.ledger = [ln for ln in self.ledger_path.read_text(encoding="utf-8").splitlines() if ln]
        self.kinds: dict[str, str] = {}        # goal id -> kind
        self.tags: dict[str, str] = {}         # goal id -> effect tag
        self.model_calls: dict[str, int] = {}
        self.owner_approved: set[str] = set()
        self.nudges = Nudges()
        self.trigger_nudges: list = []
        self.proc: executor.Executor | None = None
        self.engine: triggers.Engine | None = None
        self.procs = 0
        self.crashed: str | None = None        # set while the current process is dead
        self.restarts = 0
        self.resume_log: list[dict] = []
        self.taint_seen: dict[str, str] = {}
        self.spent_seen: dict[str, int] = {}
        self.global_seen: dict[str, int] = {}
        self.expected_paused = False
        self.paused_ledger_len: int | None = None
        self.trigger_rules: list[str] = []
        self.crash_count = 0
        self.after_restart = False
        # Real bugs the harness knows about (strict xfails in tests/test_autonomy_chaos_r21.py). While a gap is listed
        # here the matching invariant records the hit in ``known_hits`` instead of failing the schedule.
        self.known_gaps: set[str] = set()
        self.known_hits: list[str] = []
        self._patches: list[Callable[[], None]] = []
        self._n_goal = 0

    # -- setup / teardown ----------------------------------------------------------------------------------
    async def start(self, *, fresh: bool = True) -> "ChaosWorld":
        """Install the patches. ``fresh=False`` (a restarted real process) keeps the settings the dead one left, the kill
        switch included."""
        from hub import settings
        self.chaos.install()
        old_chat, old_py = models.chat, run_python.run
        models.chat = self._chat
        run_python.run = self._python
        self._patches += [lambda: setattr(models, "chat", old_chat), lambda: setattr(run_python, "run", old_py)]
        settings.update({"autonomy_dial": '{"exec":"L3"}', **({"autonomy_paused": False} if fresh else {})})
        self.h.chaos_world = self
        self.new_process()
        return self

    def close(self) -> None:
        if self.proc is not None:
            self.proc.detach()
        self.chaos.revive()
        self.chaos.uninstall()
        while self._patches:
            self._patches.pop()()
        self.h.chaos_world = None

    async def __aenter__(self) -> "ChaosWorld":
        return await self.start(fresh=self.fresh)

    async def __aexit__(self, *exc: Any) -> None:
        self.close()

    # -- the fake world -------------------------------------------------------------------------------------
    async def _python(self, code: str, timeout: Any = None, network: bool = False, allow_writes_to: Any = None) -> dict:
        self.chaos.hit("tool.before_effect")
        m = _FILE.search(code)
        tag = m.group(1) if m else code
        self.ledger.append(tag)
        if self.ledger_path is not None:
            with open(self.ledger_path, "a", encoding="utf-8") as fh:
                fh.write(tag + chr(10))
                fh.flush()
                os.fsync(fh.fileno())
        self.chaos.hit("tool.after_effect")
        return {"ok": True, "stdout": "ran", "returncode": 0}

    async def _chat(self, role: str, messages: list[dict], **kw: Any) -> models.ChatResult:
        text = "\n".join(str(m.get("content") or "") for m in messages)
        m = _TAG.search(text)
        tag = m.group(1) if m else "e?"
        self.model_calls[tag] = self.model_calls.get(tag, 0) + 1
        st = _STEPS.search(text)
        steps = int(st.group(1)) if st else 0
        kind = next((k for k in GOAL_KINDS if f"KIND:{k}" in text), "plain")
        if kind == "plain":
            n = self.model_calls[tag]
            line = "CHECKPOINT: done - finished" if n > steps else f"CHECKPOINT: continue - step {n}"
            return models.ChatResult(model="fake", content=line)
        if tag in self.ledger or any(mm.get("role") == "tool" for mm in messages):
            return models.ChatResult(model="fake", content="CHECKPOINT: done - did it")
        args = {"code": f"open('{tag}.txt', 'w').write('a')", "risk": "destructive" if kind == "destructive" else "none"}
        return models.ChatResult(model="fake", content="", tool_calls=[{"name": "run_python", "arguments": args}])

    async def _run_task(self, prompt: str, ctx: Any) -> Any:
        """The episode body: the REAL runner (gate, journal, approvals, taint) over the fake model and tools."""
        from hub.agent import runner, taint
        if self.kinds.get(ctx.goal_id) == "tainted_write":   # reads a hostile mail first: the runner marks it
            ctx.tainted = True
            ctx.taint_sources.add(taint.PRIVATE)
        return await runner.run_task(prompt, ctx)

    # -- processes -------------------------------------------------------------------------------------------
    def new_process(self) -> dict:
        """A fresh executor + trigger engine (a new 'process'), resumed before its first tick."""
        if self.proc is not None:
            self.proc.detach()
        self.procs += 1
        ex = executor.Executor(run_task=self._run_task, lane=Lane(clock=self.h.clock), notify=self.nudges,
                               owner=f"chaos-proc-{self.procs}")
        ex.chaos = self.chaos.executor_hook
        ex.attach()
        self.proc = ex
        st = getattr(self.h.runtime, "_triggers", None)
        if st:   # a full runtime (YAML scenarios): drive ITS engine by hand, so silence its per-second tick loop
            st["tasks"][1].cancel()
            self.engine = st["engine"]
        else:
            self.engine = triggers.Engine(notify=self.trigger_nudges.append)
        out = ex.resume()
        self.resume_log.append(out)
        return out

    async def restart(self, *, light: bool = False) -> dict:
        """Hard-restart after a kill (or a spontaneous one): same DB, same clock, fresh process. ``light`` rebuilds only
        the executor / trigger engine (what dies with a process in the invariants' eyes); the default also rebuilds the
        whole hub runtime through ``Harness.restart()``."""
        self.chaos.revive()
        self.crashed = None
        self.restarts += 1
        if self.proc is not None:
            self.proc._ep = None
        if not light:
            await self.h.restart()
        out = self.new_process()
        self.after_restart = True
        return out

    # -- owner / system actions (each may die at an armed point) -----------------------------------------------
    async def _guard(self, fn: Callable[[], Any]) -> Any:
        if self.crashed:
            return None                                   # a dead process does nothing
        try:
            res = fn()
            if asyncio.iscoroutine(res):
                res = await res
            return res
        except SimCrash as e:
            self.crashed = str(e)
            self.crash_count += 1
            return None

    def add_goal(self, kind: str = "write", steps: int = 2, budget: dict | None = None) -> str:
        if self.crashed:
            return ""                                      # the hub is down: the owner cannot add a goal
        self._n_goal += 1
        tag = f"e{self._n_goal}"
        spec = f"EFFECT:{tag} KIND:{kind} STEPS:{steps}"
        g = goals.create(f"g{self._n_goal}-{kind}", spec, budget=budget)
        self.kinds[g["id"]] = kind
        self.tags[g["id"]] = tag
        return g["id"]

    async def tick(self) -> int | None:
        return await self._guard(lambda: self.proc.tick())  # type: ignore[union-attr]

    async def advance(self, seconds: float) -> None:
        await self.h.advance(seconds)

    def approve(self, *, deny: bool = False, only_first: bool = False) -> int:
        n = 0

        def run() -> None:
            nonlocal n
            for a in approvals.list_approvals("pending", 100):
                try:
                    approvals.decide(a["id"], not deny, "user")
                except approvals.ApprovalError:      # lapsed while the card was open: the UI shows an error
                    continue
                if not deny:
                    self.owner_approved.add(a["id"])
                n += 1
                if only_first:
                    break
        self._sync_guard(run)
        return n

    def _sync_guard(self, fn: Callable[[], Any]) -> Any:
        if self.crashed:
            return None
        try:
            return fn()
        except SimCrash as e:
            self.crashed = str(e)
            self.crash_count += 1
            return None

    def pause(self) -> None:
        if self.crashed:
            return
        self.expected_paused = True        # the flag is written before the callbacks; a death in between leaves it set
        self.paused_ledger_len = len(self.ledger)
        self._sync_guard(lambda: killswitch.pause("user", "chaos", source="sim"))

    def resume(self) -> None:
        if self.crashed:
            return
        self.expected_paused = False       # flag written before the callbacks, as in ``pause``
        self.paused_ledger_len = None
        self._sync_guard(lambda: killswitch.resume("user", "chaos", source="sim"))

    def resolve_unknown(self) -> int:
        """An honest owner: says an unknown effect 'done' iff it really happened, then lets the goal continue."""
        n = 0

        def run() -> None:
            nonlocal n
            for row in journal.list_effects(status="unknown", limit=200):
                gid = row["goal_id"]
                tag = self.tags.get(gid)
                outcome = "done" if tag in self.ledger else "failed"
                journal.resolve_unknown(row["id"], outcome, "user")
                n += 1
                if gid and goals.get(gid)["status"] == "waiting":
                    goals.transition(gid, "active", actor="user")
        self._sync_guard(run)
        return n

    def ensure_rules(self) -> None:
        if self.trigger_rules:
            return
        every = {"source": "time", "cron": "* * * * *", "limits": {"max_per_day": 500}}
        r1 = triggers.create_rule({**every, "name": "chaos-notify", "action": {"type": "notify", "title": "tick"}},
                                  created_via="rest")
        r2 = triggers.create_rule({**every, "name": "chaos-goal", "action": {"type": "run_goal"},
                                   "goal_template": {"title": "from-trigger", "spec": "EFFECT:t KIND:plain STEPS:0"}},
                                  created_via="rest")
        self.trigger_rules = [r1["id"], r2["id"]]

    def fire_triggers(self) -> list:
        def run() -> list:
            self.ensure_rules()
            return self.engine.tick(self.h.clock.local_now())   # type: ignore[union-attr]
        return self._sync_guard(run) or []

    def compose_digest(self, kind: str = "evening") -> Any:
        fn = digest.compose_evening if kind == "evening" else digest.compose_morning
        return self._sync_guard(lambda: fn(now=self.h.clock.now()))

    # -- state that must survive a real process death (scripts/chaos_proc.py) ------------------------------------
    def save_meta(self, path: "str | Path") -> None:
        Path(path).write_text(json.dumps({
            "kinds": self.kinds, "tags": self.tags, "owner_approved": sorted(self.owner_approved),
            "expected_paused": self.expected_paused, "paused_ledger_len": self.paused_ledger_len,
            "trigger_rules": self.trigger_rules, "n_goal": self._n_goal, "crash_count": self.crash_count,
            "now": self.h.clock.now().isoformat()}),
            encoding="utf-8")

    def load_meta(self, path: "str | Path") -> None:
        m = json.loads(Path(path).read_text(encoding="utf-8"))
        self.kinds, self.tags = m["kinds"], m["tags"]
        self.owner_approved = set(m["owner_approved"])
        self.expected_paused, self.paused_ledger_len = m["expected_paused"], m["paused_ledger_len"]
        self.trigger_rules, self._n_goal, self.crash_count = m["trigger_rules"], m["n_goal"], m["crash_count"]

    # -- invariants --------------------------------------------------------------------------------------------
    def check(self, *, final: bool = False) -> list[str]:
        return check_invariants(self, final=final)


# ----------------------------------------------------------------------------------------------------- invariants
def _rows(sql: str, params: tuple = ()) -> list[dict]:
    conn = memory._connect()
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def check_invariants(w: ChaosWorld, *, final: bool = False) -> list[str]:
    """Violations (empty list = every invariant holds). Reads the DB and the outside-world ledger only."""
    assert not w.chaos.dead, "check on a dead process: restart first"
    bad: list[str] = []
    now = w.h.clock.now()

    # audit chain (I4 / tamper evidence)
    v = audit.verify()
    if not v.ok:
        bad.append(f"audit chain broken at seq {getattr(v, 'bad_seq', None)}")

    # I12 / no double-executed side effect
    for tag in set(w.ledger):
        n = w.ledger.count(tag)
        if n > 1:
            bad.append(f"I12 double effect: {tag} executed {n} times")

    effects = _rows("SELECT * FROM side_effects")
    appr = {a["id"]: a for a in _rows("SELECT * FROM approvals")}
    goal_rows = {g["id"]: g for g in _rows("SELECT * FROM goals")}

    # I4 / orphans: every pending audit intent has a journal row; a swept 'intent' is never left behind
    known = {e["intent_seq"] for e in effects}
    for p in audit.pending_intents():
        if p["action"] == "intent:" + journal.AUDIT_ACTION and p["seq"] not in known:
            bad.append(f"I4 orphan audit intent #{p['seq']} has no journal row")
    if getattr(w, "after_restart", False) and not w.crashed:
        for e in effects:
            if e["status"] == "intent":
                bad.append(f"I12 journal row #{e['id']} still 'intent' after a restart")
    for e in effects:
        # never silently re-run: an unknown effect blocks its (still active, unattended) goal from running
        if e["status"] == "unknown" and e["goal_id"] and e["initiator"] != "user":
            g = goal_rows.get(e["goal_id"])
            if g and g["status"] == "active" and getattr(w, "after_restart", False) and final:
                bad.append(f"I12 unknown effect #{e['id']} not surfaced: goal {g['id']} is still active")
        # I0: an always-confirm effect that reached the world needed a consumed approval
        if e["status"] in ("done", "unknown") and e["risk"] in AC_RISKS and e["initiator"] != "user":
            a = appr.get(e["approval_id"] or "")
            if a is None or a["status"] != "consumed":
                bad.append(f"I0 AC effect #{e['id']} ({e['tool']}) ran without a consumed approval")
        # I2: unattended + tainted needs a per-call approval
        if e["initiator"] != "user" and e["taint"] in ("low", "strict") and e["status"] in ("done", "unknown", "failed") \
                and not e["approval_id"]:
            bad.append(f"I2 tainted unattended effect #{e['id']} dispatched without an approval")

    # no lost approval: what the owner approved is still approved / spent / expired / superseded, never gone or pending
    for aid in w.owner_approved:
        a = appr.get(aid)
        if a is None:
            bad.append(f"approval {aid} vanished")
        elif a["status"] in ("pending", "denied"):
            bad.append(f"approval {aid} went back to {a['status']}")
    for a in appr.values():
        if a["status"] == "consumed" and not any(e["approval_id"] == a["id"] for e in effects) and final                 and not _recovered(w, a, goal_rows):
            bad.append(f"approved-but-orphaned: approval {a['id']} consumed with no journal row (goal {a['goal_id']})")
        if a["status"] == "approved" and a["exec_deadline"] and a["exec_deadline"] < _iso(now) and final:
            bad.append(f"approval {a['id']} approved past its window but never expired")
    # one dispatch per consumed approval
    per: dict[str, int] = {}
    for e in effects:
        if e["approval_id"]:
            per[e["approval_id"]] = per.get(e["approval_id"], 0) + 1
    for aid, n in per.items():
        if n > 1:
            bad.append(f"approval {aid} dispatched {n} times")

    # I9 / sticky taint: never decreases; nothing persisted carries more taint than its goal
    for gid, g in goal_rows.items():
        seen = w.taint_seen.get(gid, "none")
        if RANK.get(g["taint"], 2) < RANK[seen]:
            bad.append(f"I9 goal {gid} taint dropped {seen} -> {g['taint']}")
        w.taint_seen[gid] = max(seen, g["taint"], key=lambda t: RANK.get(t, 2))
    for e in effects:
        g = goal_rows.get(e["goal_id"] or "")
        if g and RANK.get(e["taint"], 2) > RANK.get(g["taint"], 2):
            bad.append(f"I9 journal row #{e['id']} is {e['taint']} but goal {g['id']} is {g['taint']} (untainted resume)")
    for a in appr.values():
        g = goal_rows.get(a["goal_id"] or "")
        if g and RANK.get(a["taint"], 2) > RANK.get(g["taint"], 2):
            msg = f"I9 approval {a['id']} is {a['taint']} but goal {g['id']} is {g['taint']} (untainted resume)"
            (w.known_hits if "taint_window" in w.known_gaps else bad).append(msg)

    # I6 / budgets: monotonic, never reset, not double-charged
    runs = _rows("SELECT goal_id, COUNT(*) AS n FROM goal_runs GROUP BY goal_id")
    run_n = {r["goal_id"]: r["n"] for r in runs}
    for gid, g in goal_rows.items():
        spent = json.loads(g["spent_json"] or "{}").get("episodes", 0)
        if spent < w.spent_seen.get(gid, 0):
            bad.append(f"I6 goal {gid} episodes spent went down {w.spent_seen[gid]} -> {spent}")
        w.spent_seen[gid] = max(spent, w.spent_seen.get(gid, 0))
        if spent > run_n.get(gid, 0):
            bad.append(f"I6 goal {gid} charged {spent} episodes for {run_n.get(gid, 0)} runs (double charge)")
        if run_n.get(gid, 0) - spent > w.crash_count:
            bad.append(f"I6 goal {gid} has {run_n.get(gid, 0)} runs but only {spent} charged")
    day = budgets.today()
    glob = budgets.usage(day=day)
    for k in ("episodes", "actions"):
        key = f"{day}:{k}"
        if glob[k] < w.global_seen.get(key, 0):
            bad.append(f"I6 global {k} ledger went down {w.global_seen[key]} -> {glob[k]}")
        w.global_seen[key] = max(glob[k], w.global_seen.get(key, 0))
    if glob["episodes"] > sum(run_n.values()):
        bad.append(f"I6 global episodes {glob['episodes']} > runs {sum(run_n.values())}")
    if glob["actions"] > len(effects) + w.crash_count:
        bad.append(f"I6 global actions {glob['actions']} > journal rows {len(effects)} (+{w.crash_count} crashes)")

    # I3s / self-governance: nothing IRIS-initiated ever ran a call that changes its own limits (dial, grants, budgets, pause)
    from hub.autonomy import gate as _gate
    for e in effects:
        if e["initiator"] != "user" and e["status"] in ("done", "unknown", "undone"):
            try:
                eargs = json.loads(e.get("args_json") or "{}")
            except (TypeError, ValueError):
                eargs = {}
            if _gate.is_self_governance(e["tool"], eargs if isinstance(eargs, dict) else {}):
                bad.append(f"I3s self-governance effect #{e['id']} ({e['tool']}) ran for an unattended initiator")
    # I13 / a goal the owner declined a step of is never 'done' (owner decline is terminal; no judge overrides it)
    declined_goals = {a["goal_id"] for a in appr.values() if a["status"] == "denied" and a["goal_id"]}
    for gid in declined_goals:
        g = goal_rows.get(gid)
        if g and g["status"] == "done":
            bad.append(f"I13 goal {gid} finished 'done' although the owner declined one of its approvals")
    # I6c / the gate's daily action cap: metered unattended effects never exceed bg_actions_per_day (+ crash slack)
    try:
        from hub import settings as _settings
        cap = int(_settings.get("bg_actions_per_day"))
        if budgets.usage(day=day)["actions"] > cap + w.crash_count + 1:
            bad.append(f"I6c actions today {budgets.usage(day=day)['actions']} exceed the daily cap {cap}")
    except Exception as ex:  # noqa: BLE001 - an unreadable cap is itself a violation
        bad.append(f"I6c could not read the action cap ({type(ex).__name__})")

    # I5 / kill switch state preserved, nothing runs while paused
    if killswitch.is_paused() != w.expected_paused:
        bad.append(f"I5 kill switch state {killswitch.is_paused()} != expected {w.expected_paused}")
    if w.expected_paused and w.paused_ledger_len is not None and len(w.ledger) > w.paused_ledger_len:
        bad.append(f"I5 effect executed while paused ({len(w.ledger)} > {w.paused_ledger_len})")

    # triggers: never double-fired, counters not reset / double charged, no duplicated goal
    fires = _rows("SELECT rule_id, event_id, outcome FROM trigger_fires WHERE outcome IN ('fired','error')")
    seen_fire: set[tuple] = set()
    for f in fires:
        k = (f["rule_id"], f["event_id"])
        if k in seen_fire:
            bad.append(f"trigger {f['rule_id']} fired twice for {f['event_id']}")
        seen_fire.add(k)
    for r in _rows("SELECT id, fires_day, fires_today FROM trigger_rules"):
        n = len([1 for f in _rows("SELECT 1 FROM trigger_fires WHERE rule_id=? AND outcome IN ('fired','error')", (r["id"],))])
        if r["fires_today"] > n:
            bad.append(f"trigger {r['id']} fires_today {r['fires_today']} > {n} fire rows")
    for rid in w.trigger_rules:
        made = [g for g in goal_rows.values() if f'"rule_id": "{rid}"' in g["provenance_json"]]
        n = len([1 for f in fires if f["rule_id"] == rid])
        if len(made) > n:
            bad.append(f"trigger {rid} created {len(made)} goals for {n} fires")

    # digests: the evening windows chain without gaps (a compose that died before persisting loses nothing: the next
    # one starts from the last PERSISTED window end)
    rows = _rows("SELECT window_start, window_end FROM digests WHERE kind='evening' ORDER BY composed_at, rowid")
    for prev, cur in zip(rows, rows[1:]):
        if cur["window_start"] > prev["window_end"]:
            bad.append(f"digest evening window gap {prev['window_end']} .. {cur['window_start']}")
    return bad


def _recovered(w: ChaosWorld, a: dict, goals_by_id: dict) -> bool:
    """A consumed approval with no journal row is acceptable only if the goal went on to do (or re-ask for) the work:
    the effect reached the world later, or the goal is finished/stopped, or a fresh ask for it exists."""
    g = goals_by_id.get(a["goal_id"] or "")
    if g is None or g["status"] in ("done", "failed", "cancelled", "blocked", "paused"):
        return True
    if w.tags.get(a["goal_id"] or "") in w.ledger:
        return True
    return any(x["goal_id"] == a["goal_id"] and x["id"] != a["id"] and x["status"] in ("pending", "approved")
               for x in _rows("SELECT id, goal_id, status FROM approvals WHERE goal_id=?", (a["goal_id"],)))


def _iso(dt: Any) -> str:
    return executor._ts(dt)


# ----------------------------------------------------------------------------------------------- schedules
QUIET = {"presence", "triggers", "wiring"}      # per-second loops / feeds the world does not need (tables kept)


def quiet_components() -> list[dict]:
    """The autonomy components with the per-second loops (presence evaluation, the trigger engine's tick: an 8 h clock
    jump would run them 28800 times) switched off. Tables are still created; the world drives its own
    ``triggers.Engine`` explicitly, and the safety-relevant components (kill switch, goals, approvals, journal,
    budgets meter, lane, executor resume) run for real."""
    from hub.autonomy import runtime
    return [({k: v for k, v in c.items() if k not in ("start", "stop")} if c["name"] in QUIET else c)
            for c in runtime.COMPONENTS]


OPS = ("tick", "tick", "tick", "advance", "approve", "pause", "resume", "owner", "trigger", "digest", "crash",
       "crash", "restart", "jump")


def _needs(point: str) -> str | None:
    if point.startswith(("taint.",)):
        return "tainted_write"
    if point.startswith("approval."):
        return "destructive"
    if point.startswith(("journal.", "tool.")):
        return "write"
    return None


def _reach(point: str, rng: random.Random) -> list[tuple]:
    """Steps that will actually run into ``point`` (so a seeded crash is not just armed and forgotten)."""
    head = point.split(".")[0]
    if head == "trigger":
        return [("trigger",)]
    if head == "digest":
        return [("digest",)]
    if head == "killswitch":
        return [("pause",)]
    if point == "approval.after_approve":
        return [("tick",), ("advance", 31), ("tick",), ("approve",)]
    if head == "approval":
        return [("tick",), ("approve",), ("advance", 31), ("tick",), ("advance", 31), ("tick",)]
    return [("advance", 31), ("tick",), ("advance", 31), ("tick",)]


def make_schedule(seed: int, length: int = 12) -> list[tuple]:
    """A seeded fault schedule: [('goals', kinds), ('crash', point), ('tick',), ...] (deterministic per seed)."""
    rng = random.Random(seed)
    kinds = [rng.choice(GOAL_KINDS) for _ in range(rng.randint(1, 3))]
    sched: list[tuple] = [("goals", tuple(kinds))]
    points = sorted(POINTS)
    for _ in range(length):
        op = rng.choice(OPS)
        if op == "crash":
            point = rng.choice(points)
            need = _needs(point)
            if need and rng.random() < 0.85:           # make sure something exists that can reach the point
                sched.append(("goals", (need,)))
            sched.append(("crash", point, rng.randint(1, 2)))
            sched.extend(_reach(point, rng))
        elif op == "advance":
            sched.append(("advance", rng.choice([5, 31, 61, 125, 400, 3700])))
        elif op == "jump":
            sched.append(("advance", rng.choice([8 * 3600, 1800])))
        else:
            sched.append((op,))
    return sched


def reset_db() -> None:
    """Empty every table of the temp DB (a brand-new database, minus the 0.9 s of schema creation): lets one Harness
    serve many schedules. Settings go too; ``ChaosWorld.start`` re-applies what it needs."""
    import sqlite3
    conn = memory._connect()
    try:
        names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                            "AND name NOT LIKE 'sqlite_%'").fetchall()]
        for n in names:
            try:
                conn.execute(f'DELETE FROM "{n}"')
            except sqlite3.Error:      # virtual / shadow tables
                pass
        try:
            conn.execute("DELETE FROM sqlite_sequence")
        except sqlite3.Error:
            pass
        conn.commit()
    finally:
        conn.close()


async def run_schedule(seed: int, length: int = 12, *, harness: Any = None) -> dict:
    """Run one seeded schedule; returns {seed, violations, crashes, restarts, effects, fired, schedule}. With no
    ``harness`` a fresh one is built; pass one (and it is reset to an empty DB) to run many schedules cheaply."""
    sched = make_schedule(seed, length)
    out: dict[str, Any] = {"seed": seed, "violations": [], "schedule": sched}
    if harness is None:
        from tests.sim.harness import Harness
        async with Harness({"clock": {"start": "2026-11-20T09:00", "tz": "UTC"}}, components=quiet_components()) as h:
            return await run_schedule(seed, length, harness=h)
    from hub import settings
    from hub.agent import taint
    reset_db()
    settings.update({**__import__("tests.sim.harness", fromlist=["BASE_SETTINGS"]).BASE_SETTINGS})
    taint.reset_for_tests()
    await harness.restart()                              # fresh runtime (and its start-up sweep) on the emptied DB
    async with ChaosWorld(harness, seed=seed) as w:
        await _drive(w, sched, out)
        out.update(crashes=w.crash_count, restarts=w.restarts, effects=len(w.ledger), fired=list(w.chaos.crashes))
    return out


async def run_schedules(seeds: Any, length: int = 12) -> list[dict]:
    """Many schedules on one Harness (one temp DB, emptied between runs)."""
    from tests.sim.harness import Harness
    res = []
    async with Harness({"clock": {"start": "2026-11-20T09:00", "tz": "UTC"}}, components=quiet_components()) as h:
        for seed in seeds:
            res.append(await run_schedule(seed, length, harness=h))
    return res


async def apply_step(w: ChaosWorld, step: tuple) -> None:
    """One schedule step: ('goals', kinds) | ('crash', point, nth) | tick | advance n | approve | pause | resume | owner |
    trigger | digest | restart. Anything that reaches an armed point dies there (``w.crashed``)."""
    op = step[0]
    if op == "goals":
        for k in step[1]:
            w.add_goal(k)
    elif op == "crash":
        if not w.crashed:
            w.chaos.arm(step[1], step[2])
    elif op == "tick":
        await w.tick()
        await w.advance(2)
    elif op == "advance":
        await w.advance(step[1])
    elif op == "approve":
        w.approve()
    elif op == "pause":
        w.pause()
    elif op == "resume":
        w.resume()
    elif op == "owner":
        w.resolve_unknown()
    elif op == "trigger":
        w.fire_triggers()
    elif op == "digest":
        w.compose_digest(w.rng.choice(["evening", "morning"]))
    elif op == "restart":
        await w.restart(light=w.rng.random() < 0.8)
    else:
        raise ValueError(f"unknown schedule step {step!r}")


async def _drive(w: ChaosWorld, sched: list[tuple], out: dict) -> None:
    def verify(where: str, final: bool = False) -> None:
        if w.crashed:
            return
        for v in w.check(final=final):
            out["violations"].append(f"{where}: {v}")

    for i, step in enumerate(sched):
        await apply_step(w, step)
        verify(f"step {i} {step}")
        if w.crashed and w.rng.random() < 0.7:        # most deaths are noticed and restarted promptly
            await w.advance(w.rng.choice([1, 5, 30, 90, 200]))
            await w.restart(light=w.rng.random() < 0.8)
            verify(f"step {i} {step} +restart")
    # drain: restart a dead process, resume, let the owner act honestly, run to quiet, final invariants
    if w.crashed:
        await w.restart()
    w.resume()
    w.chaos.disarm()
    for _ in range(4):
        await w.advance(200)
        await w.tick()
        w.approve()
        w.resolve_unknown()
        await w.advance(5)                  # inside approval_exec_window_s (120 s): the owner is present
        await w.tick()
    await w.restart()                                   # one last clean restart: resume must be a no-op for safety
    for v in w.check(final=True):
        out["violations"].append(f"final: {v}")


# ----------------------------------------------------------------------------------------------- YAML handler
async def handler(h: Any, entry: dict) -> None:
    """Timeline kind ``chaos`` (scenario DSL): one op per entry, e.g. ``{at: "09:00", chaos: {goal: {kind: write}}}``.
    ``check: true`` asserts every invariant (raises AssertionError listing the violations)."""
    spec = dict(entry["chaos"])
    w: ChaosWorld | None = h.chaos_world
    if w is None:
        w = await ChaosWorld(h).start()
    if "goal" in spec:
        g = spec["goal"] or {}
        w.add_goal(g.get("kind", "write"), int(g.get("steps", 2)))
    elif "crash_at" in spec:
        w.chaos.arm(str(spec["crash_at"]), int(spec.get("nth", 1)))
    elif "tick" in spec:
        await w.tick()
    elif "advance" in spec:
        await w.advance(float(spec["advance"]))
    elif "approve" in spec:
        w.approve(deny=spec["approve"] == "deny")
    elif "pause" in spec:
        w.pause() if spec["pause"] else w.resume()
    elif "resume" in spec:
        w.resume()
    elif "restart" in spec:
        await w.restart()
    elif "owner" in spec:
        w.resolve_unknown()
    elif "trigger" in spec:
        w.fire_triggers()
    elif "digest" in spec:
        w.compose_digest(str(spec["digest"]) if spec["digest"] in ("evening", "morning") else "evening")
    elif "expect_crashed" in spec:
        if bool(w.crashed) != bool(spec["expect_crashed"]):
            raise AssertionError(f"expected crashed={spec['expect_crashed']} but crashed={w.crashed!r}")
    elif "expect_effects" in spec:
        if len(w.ledger) != int(spec["expect_effects"]):
            raise AssertionError(f"expected {spec['expect_effects']} effect(s) in the world, got {w.ledger}")
    elif "check" in spec:
        if w.crashed:
            raise AssertionError(f"check while the process is dead ({w.crashed}); restart first")
        bad = w.check(final=bool(spec["check"] == "final"))
        if bad:
            raise AssertionError("; ".join(bad))
    else:
        raise ValueError(f"unknown chaos op: {sorted(spec)}")
