"""Step verification (autonomy refresh R08, design 5.6 "Verify"). Security-critical: READ-ONLY enforcement.

A plan step carries an expected observable outcome: ``verify = {kind, spec}``. The mechanical kinds are run by the
executor itself, with no model, using READ-ONLY tools only:

    readback        run one named read-only tool and (optionally) require its output to contain a string
    file_exists     the file is there (``file_hash`` through the sandboxed file tools)
    process_state   a named process is (or is not) running (``process_list``)
    http_status     one plain GET returns the expected status code (``http_request``, no body/headers)
    user_confirm    NOT mechanical: the goal waits for the owner ("did it work?")
    judge           NOT mechanical: an observe-only episode on the fast model decides (see planner/executor)

Why this is safe, in layers (each tested in tests/test_goal_loop.py):
  1. ``validate_spec`` rejects a spec whose tool is not read-only when the PLAN is accepted (the model gets the
     error back and fixes it), so a poisoned plan cannot even store a side-effecting "verification".
  2. ``run`` re-checks at execution time (the registry may have changed; a stored plan may be old): the tool must
     be on the read-only allowlist (``gate.build_call(...).read_only``), assessed risk ``none``, not always-confirm,
     not a protected path, domain ``observe``; plain GET is the only network shape.
  3. The call still goes through the wired gate (``gate.decide`` with ``attended=False``, the goal's taint): anything
     but ALLOW (paused, breaker, fallback, taint) is a failed verification, never a bypass.
  4. The registry gets a confirmer that always says no, so even a misclassified tool cannot run an approved write.
A verification can therefore never cause a side effect; at worst it reports "could not verify".
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping

log = logging.getLogger("iris.autonomy.verify")

KINDS = ("readback", "file_exists", "process_state", "http_status", "user_confirm", "judge")
MECHANICAL = frozenset({"readback", "file_exists", "process_state", "http_status"})
MAX_SPEC_TEXT = 400
MAX_ARGS_JSON = 2000
VERIFY_TIMEOUT_S = 30.0

Dispatch = Callable[..., Awaitable[str]]


class VerifyError(ValueError):
    """A verify spec the planner refuses (bad kind, bad shape, tool not read-only)."""


@dataclass
class VerifyResult:
    ok: bool
    detail: str
    kind: str = ""
    evidence: dict = field(default_factory=dict)


def _text(spec: Mapping, key: str, *, required: bool = False, limit: int = MAX_SPEC_TEXT) -> str:
    v = spec.get(key)
    if v is None or v == "":
        if required:
            raise VerifyError(f"verify spec needs '{key}'")
        return ""
    if not isinstance(v, str):
        raise VerifyError(f"verify spec '{key}' must be text")
    if len(v) > limit:
        raise VerifyError(f"verify spec '{key}' is too long (max {limit})")
    return v


def is_read_only_tool(tool: str, args: Mapping | None = None) -> tuple[bool, str]:
    """(ok, reason). True only for a call that cannot change anything: on the read-only allowlist, risk ``none``,
    not always-confirm, domain ``observe``. Plain GET ``http_request`` is the one extra shape (no body/headers)."""
    from hub.autonomy import gate
    try:
        call = gate.build_call(tool, dict(args or {}))
    except Exception as e:  # noqa: BLE001 - cannot classify: refuse
        return False, f"could not classify {tool!r} ({type(e).__name__})"
    if tool == "http_request":
        a = dict(args or {})
        method = str(a.get("method") or "GET").upper()
        if method not in ("GET", "HEAD") or a.get("body") or a.get("headers"):
            return False, "http_request must be a plain GET/HEAD with no body or headers"
        if call.risk != "none" or call.always_confirm:
            return False, "http_request is not plain here"
        try:
            _check_url(str(a.get("url") or ""))
        except VerifyError as e:
            return False, str(e)
        return True, ""
    if not call.read_only:
        return False, f"{tool!r} is not a read-only tool"
    if call.risk != "none" or call.always_confirm:
        return False, f"{tool!r} with these arguments is not free to run"
    if call.domain != "observe":
        return False, f"{tool!r} is in domain {call.domain!r}, not observe"
    return True, ""


def validate_spec(kind: str, spec: Any) -> dict:
    """Normalise one verify spec or raise ``VerifyError``. Also the static read-only check (layer 1)."""
    if kind not in KINDS:
        raise VerifyError(f"verify kind must be one of {list(KINDS)}")
    if not isinstance(spec, Mapping):
        raise VerifyError("verify spec must be an object")
    if kind == "readback":
        tool = _text(spec, "tool", required=True, limit=80)
        args = spec.get("args") or {}
        if not isinstance(args, Mapping) or len(json.dumps(args, default=str)) > MAX_ARGS_JSON:
            raise VerifyError("readback args must be a small object")
        ok, why = is_read_only_tool(tool, args)
        if not ok:
            raise VerifyError(f"readback may only use read-only tools: {why}")
        contains = _text(spec, "contains")
        if not contains.strip():
            raise VerifyError("readback needs 'contains': a read that checks nothing verifies nothing")
        return {"tool": tool, "args": dict(args), "contains": contains}
    if kind == "file_exists":
        return {"path": _text(spec, "path", required=True, limit=500), "contains": ""}
    if kind == "process_state":
        name = _text(spec, "name", required=True, limit=80)
        if not re.fullmatch(r"[A-Za-z0-9 ._+\-]{1,80}", name):
            raise VerifyError("process name has odd characters")
        running = spec.get("running", True)
        if not isinstance(running, bool):
            raise VerifyError("'running' must be true or false")
        return {"name": name, "running": running}
    if kind == "http_status":
        url = _text(spec, "url", required=True, limit=500)
        if not re.match(r"^https?://", url):
            raise VerifyError("http_status needs an http(s) url")
        _check_url(url)
        status = spec.get("status", 200)
        if isinstance(status, bool) or not isinstance(status, int) or not 100 <= status <= 599:
            raise VerifyError("'status' must be an HTTP status code")
        return {"url": url, "status": status}
    if kind == "user_confirm":
        return {"question": _text(spec, "question", required=True)}
    return {"criteria": _text(spec, "criteria", required=True)}      # judge


def _parse(raw: Any) -> tuple[bool, dict, str]:
    """(ok, parsed-dict, text) from a tool result string/dict."""
    if isinstance(raw, Mapping):
        d = dict(raw)
    else:
        try:
            d = json.loads(raw) if isinstance(raw, str) else {}
        except json.JSONDecodeError:
            return False, {}, str(raw)[:4000]          # an unparseable result is never "ok" (fail closed)
        if not isinstance(d, dict):
            return False, {}, str(raw)[:4000]
    ok = bool(d.get("ok", True))
    return ok, d, (raw if isinstance(raw, str) else json.dumps(raw, default=str))[:4000]


def _goal_hosts(goal: Mapping) -> frozenset:
    """Hosts the OWNER named in the goal (title + spec). A goal that has ever seen untrusted content names none."""
    if goal.get("taint", "none") != "none":
        return frozenset()
    from hub.agent import runner
    ctx = runner.TaskContext()
    runner._seed_context_hosts(ctx, f"{goal.get('title', '')}\n{goal.get('spec', '')}")
    return frozenset(ctx.context_hosts)


def _check_url(url: str) -> None:
    from urllib.parse import urlsplit
    u = urlsplit(url)
    if u.username or u.password or len(u.query) + len(u.fragment) > 16:
        raise VerifyError("a verification URL cannot carry credentials or a long query (it could smuggle data out)")


async def _call(tool: str, args: dict, goal: Mapping, dispatch: Dispatch | None) -> tuple[bool, dict, str]:
    """Layers 2-4: re-check read-only, ask the gate, run with a refusing confirmer."""
    from hub.autonomy import gate as agate
    ok, why = is_read_only_tool(tool, args)
    if not ok:
        raise VerifyError(why)
    taint = goal.get("taint", "none")
    taint = taint if taint in ("none", "low", "strict") else "strict"
    hosts = _goal_hosts(goal)
    call = agate.build_call(tool, args, None, hosts)
    decision = agate.decide(call, agate.GateContext(attended=False, initiator="goal", taint=taint,
                                                    goal_id=goal.get("id")), agate.state_from_settings())
    if decision.verdict is not agate.Verdict.ALLOW:
        raise VerifyError(f"the gate did not allow this check ({decision.verdict.value}: {decision.reason})")
    from hub.agent import risk
    extra = risk.extra_gate(tool, dict(args), autonomous=False, tainted=False, allow_autonomous_exec=True,
                            context_hosts=hosts)      # the same URL-host rules every other unattended call gets
    if extra:
        raise VerifyError(f"the check needs a host you named in the goal ({extra[0]})")

    async def refuse(_request: dict) -> bool:       # a misclassified tool must still not run an approved write
        return False

    if dispatch is None:
        from hub.tools import registry
        dispatch = registry.async_dispatch
    import asyncio
    raw = await asyncio.wait_for(dispatch(tool, dict(args), None, None, confirmer=refuse), VERIFY_TIMEOUT_S)
    return _parse(raw)


async def run_mechanical(kind: str, spec: Mapping, goal: Mapping, *, dispatch: Dispatch | None = None) -> VerifyResult:
    """Run one mechanical verification. Never raises: any problem is a failed verification with the reason."""
    try:
        if kind not in MECHANICAL:
            return VerifyResult(False, f"{kind} is not a mechanical verification", kind)
        s = validate_spec(kind, spec)
        if kind == "readback":
            ok, _d, text = await _call(s["tool"], s["args"], goal, dispatch)
            if not ok:
                return VerifyResult(False, f"{s['tool']} reported an error", kind)
            if s["contains"] and s["contains"].lower() not in text.lower():
                return VerifyResult(False, f"{s['tool']} output did not contain {s['contains'][:60]!r}", kind)
            return VerifyResult(True, f"{s['tool']} read back as expected", kind)
        if kind == "file_exists":
            ok, _d, _t = await _call("file_hash", {"path": s["path"]}, goal, dispatch)
            return VerifyResult(ok, f"{s['path'][:80]} {'exists' if ok else 'is not there'}", kind)
        if kind == "process_state":
            ok, _d, text = await _call("process_list", {"limit": 200}, goal, dispatch)
            if not ok:
                return VerifyResult(False, "could not list processes", kind)
            if not s["running"] and not any(isinstance(v, list) and v for v in _d.values()):
                return VerifyResult(False, "the process list was empty; cannot say it is not running", kind)
            running = s["name"].lower() in text.lower()
            return VerifyResult(running == s["running"],
                                f"{s['name']} is {'running' if running else 'not running'}", kind)
        ok, d, _t = await _call("http_request", {"method": "GET", "url": s["url"], "max_chars": 200}, goal, dispatch)
        code = d.get("status") if d.get("status") is not None else d.get("status_code")
        if not ok and code is None:
            return VerifyResult(False, "the request failed", kind)
        return VerifyResult(code == s["status"], f"GET returned {code}", kind)
    except VerifyError as e:
        return VerifyResult(False, str(e)[:300], kind)
    except Exception as e:  # noqa: BLE001 - cannot verify is not "verified"
        log.exception("verification %s failed to run", kind)
        return VerifyResult(False, f"could not verify ({type(e).__name__})", kind)


_VERDICT_RE = re.compile(r"^\s*VERDICT:\s*(pass|fail)\b\s*[-:—]?\s*(.*)$", re.IGNORECASE | re.MULTILINE)


def parse_verdict(answer: str) -> VerifyResult:
    """A judge episode's last ``VERDICT: pass|fail - reason`` line. No line means fail (never a silent pass)."""
    found = _VERDICT_RE.findall(answer or "")
    if not found:
        return VerifyResult(False, "the judge gave no verdict", "judge")
    word, why = found[-1]
    return VerifyResult(word.lower() == "pass", (why.strip() or word)[:300], "judge")


# ------------------------------------------------------------------------------------------ user_confirm (fail closed)
CONFIRM_WORDS = frozenset({"yes", "yep", "yeah", "y", "confirm", "confirmed", "approved", "approve", "done",
                           "correct", "true"})
CONFIRM_TTL_S = 24 * 3600


def is_affirmative(answer: Any) -> bool:
    """True only for an explicit affirmative: the boolean True (an approval-card style answer) or EXACTLY one of
    ``CONFIRM_WORDS`` (case and trailing punctuation ignored). 'maybe', 'not yet', 'yes but don't', long text that
    contains 'yes', empty and anything else is False."""
    if answer is True:
        return True
    if not isinstance(answer, str) or len(answer) > 40:
        return False
    return answer.strip().lower().rstrip(".!") in CONFIRM_WORDS


def confirm_verdict(notes: list, *, question_id: str, since: str, risky: bool) -> VerifyResult:
    """Did an authenticated owner explicitly confirm THIS question? Only a reply note carrying
    ``data = {confirm_id == question_id, attended: True, tainted: False, answer: <affirmative>}`` counts. Silence,
    a resume with no reply, a wrong question id, tainted or unattended replies, ambiguous text: NOT verified.
    A voice 'yes' is enough only for a low-risk step; a risky one must use the normal approval path."""
    if not question_id:
        return VerifyResult(False, "no pending question to confirm", "user_confirm")
    for n in reversed(notes):
        d = n.get("data") or {}
        if n.get("kind") != "user" or n.get("ts", "") < since or d.get("confirm_id") != question_id:
            continue
        if d.get("attended") is not True or d.get("tainted") is not False:
            return VerifyResult(False, "that reply did not come from you directly", "user_confirm")
        if d.get("voice") and risky:
            return VerifyResult(False, "a spoken yes is not enough for a risky step; approve it on screen",
                                "user_confirm")
        if is_affirmative(d.get("answer")):
            return VerifyResult(True, "you confirmed it", "user_confirm")
        return VerifyResult(False, "you did not confirm it", "user_confirm")
    return VerifyResult(False, "no confirmation from you", "user_confirm")
