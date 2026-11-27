"""Tool router: decide which tool definitions the agent model is OFFERED for one request.

The model has a small context window (agent role: 16k tokens) and IRIS has hundreds of tools, so offering all of them
means the model never sees most of them. ``select_tools`` picks a short, relevant list (a small always-on core plus the
best lexical/alias matches) that fits a character budget.

Rules this module keeps (tests/test_router*.py):

* Pure and deterministic: no model call, no network, no clock; the same inputs give the same list.
* VISIBILITY IS NOT PERMISSION. The router only narrows what is offered. The risk gate, policy, taint and approvals
  still judge every actual call (hub/agent/runner.py also refuses a call to a tool that was not offered).
* Third-party text (``mcp__*`` / ``skill__*`` descriptions) can never raise its own rank by keyword stuffing: only
  the name counts in full, the description counts once per distinct word and is capped.
* Logs carry counts only, never the request text.
"""
from __future__ import annotations

import fnmatch
import json
import logging
import math
import os
import re
import unicodedata
from dataclasses import dataclass, field

from hub.tools.router_aliases import ALIASES

log = logging.getLogger("iris.router")

# Always offered (when present and allowed): the common agent basics. Kept small on purpose.
CORE_TOOLS: tuple[str, ...] = (
    "find_tools", "web_search", "file_read", "file_list", "file_write", "memory_recall", "memory_write",
    "system_info", "execute_command", "timer_set",
)   # heavy schemas (schedule, file_search, web_fetch, ask_user) are reached by the alias table instead
MAX_TOOLS = 30                 # hard cap on the offered list (before mid-task expansion)
MAX_EXTRA = 15                 # tools find_tools may add to one task
BUDGET_FRACTION = 0.30         # of the agent role's context window
THIRD_PARTY_PREFIXES = ("mcp__", "skill__", "forge__")
_SHORT_DESC = 200              # non-core descriptions longer than this are cut to their first sentence
_DESC_LONG = 240

_ALIAS_BOOST = 14.0
_NAMED_BOOST = 30.0
_HISTORY_BOOST = 5.0
_THIRD_PARTY_DESC_CAP = 2.0

_TOKEN = re.compile(r"[a-z0-9]+")
_CTRL = re.compile("[\x00-\x1f\x7f-\x9f​-‏‪-‮⁦-⁩﻿]")
_STOP = frozenset("""a an the and or of to in on for with from by at as is are was were be been it its this that these those
i me my we our you your do does did can could should would will what which who whom how when where why not no yes
please just about into over under than then so if but any some all more most very also get got give show tell make
need want like use using find look""".split())


@dataclass
class RouterResult:
    tools: list[dict]
    names: list[str]
    reasons: dict[str, str] = field(default_factory=dict)
    dropped: int = 0
    chars: int = 0
    budget: int = 0


def _stem(w: str) -> str:
    if len(w) > 5 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 5 and w.endswith("ing"):
        return w[:-3]
    if len(w) > 4 and w.endswith("ed"):
        return w[:-2]
    if len(w) > 3 and w.endswith("es") and w[-3] in "sxz":
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", str(text or "")).casefold()


def _tokens(text: str, *, keep_stop: bool = False) -> list[str]:
    out = []
    for w in _TOKEN.findall(_norm(text).replace("_", " ")):
        if not keep_stop and (w in _STOP or len(w) < 2):
            continue
        out.append(_stem(w))
    return out


def _clean(text: str, cap: int) -> str:
    s = " ".join(_CTRL.sub(" ", unicodedata.normalize("NFKC", str(text or ""))).split())
    return s if len(s) <= cap else s[: cap - 1] + "…"


def _first_sentence(desc: str, cap: int = _SHORT_DESC) -> str:
    s = " ".join(str(desc or "").split())
    m = re.search(r"(?<=[.!?])\s", s)
    first = s[: m.start()] if m else s
    return first if len(first) <= cap else first[: cap - 1].rstrip() + "…"


def is_third_party(name: str) -> bool:
    return name.startswith(THIRD_PARTY_PREFIXES)


def default_budget_chars(num_ctx: int | None = None) -> int:
    """30% of the agent role's context window, in characters (env ``IRIS_ROUTER_BUDGET_CHARS`` overrides)."""
    env = os.environ.get("IRIS_ROUTER_BUDGET_CHARS", "").strip()
    if env.isdigit() and int(env) >= 2000:
        return int(env)
    try:
        from hub import models
        ctx = num_ctx or int(models.ROLE_DEFAULTS["agent"]["num_ctx"])
        cpt = float(models._CHARS_PER_TOKEN)
    except Exception as e:  # noqa: BLE001 - a sane default beats failing a task
        log.debug("router budget fell back to the default: %s", e)
        ctx, cpt = (num_ctx or 16384), 3.6
    return int(ctx * cpt * BUDGET_FRACTION)


def enabled() -> bool:
    return os.environ.get("IRIS_TOOL_ROUTER", "1").strip().lower() not in ("0", "off", "false", "no")


# ------------------------------------------------------------------------------------------------- the index
class _Index:
    """Inverted index over one set of definitions: term -> [(doc, name weight, description weight)]."""

    def __init__(self, defs: list[dict]):
        self.names: list[str] = []
        self.third: list[bool] = []
        self.postings: dict[str, list[tuple[int, float, float]]] = {}
        self.dl: list[float] = []
        for d in defs:
            fn = d.get("function", {})
            name = str(fn.get("name") or "")
            if not name:
                continue
            i = len(self.names)
            self.names.append(name)
            third = is_third_party(name)
            self.third.append(third)
            desc = str(fn.get("description") or "")
            name_tf: dict[str, float] = {}
            desc_tf: dict[str, float] = {}
            for t in _tokens(name):
                name_tf[t] = name_tf.get(t, 0.0) + 4.0
            if third:
                # third-party text: sanitized, short, every distinct word counts once
                for t in set(_tokens(_clean(desc, 160))):
                    desc_tf[t] = 1.0
            else:
                first = _first_sentence(desc, 400)
                for t in _tokens(first):
                    desc_tf[t] = desc_tf.get(t, 0.0) + 2.0
                for t in _tokens(desc[len(first):]):
                    desc_tf[t] = desc_tf.get(t, 0.0) + 0.5
            self.dl.append(sum(name_tf.values()) + sum(desc_tf.values()))
            for t in set(name_tf) | set(desc_tf):
                self.postings.setdefault(t, []).append((i, name_tf.get(t, 0.0), desc_tf.get(t, 0.0)))
        self.avgdl = (sum(self.dl) / len(self.dl)) if self.dl else 1.0


_INDEX_CACHE: dict[tuple, _Index] = {}


def _index_for(defs: list[dict]) -> _Index:
    key = tuple((d.get("function", {}).get("name"), hash(d.get("function", {}).get("description"))) for d in defs)
    idx = _INDEX_CACHE.get(key)
    if idx is None:
        if len(_INDEX_CACHE) >= 8:
            _INDEX_CACHE.clear()
        idx = _INDEX_CACHE[key] = _Index(defs)
    return idx


_ALIAS_RE = [(re.compile(p), t) for p, t in ALIASES]


def _history_info(history: list | None) -> tuple[set[str], str]:
    """(tool names used earlier in the conversation, text of the last two user turns)."""
    used: set[str] = set()
    users: list[str] = []
    for m in history or []:
        if not isinstance(m, dict):
            continue
        if m.get("role") == "tool" and m.get("tool_name"):
            used.add(str(m["tool_name"]))
        for c in m.get("tool_calls") or []:
            n = (c.get("function") or {}).get("name") if isinstance(c, dict) else None
            if n:
                used.add(str(n))
        if m.get("role") == "user" and isinstance(m.get("content"), str):
            users.append(m["content"])
    return used, " ".join(u[:300] for u in users[-2:])


def _size(d: dict) -> int:
    return len(json.dumps(d)) + 2     # same measure as models.limit_messages (+ the list separator)


def _compact(d: dict) -> dict:
    """A shorter copy for a non-core tool: first-sentence description, short parameter hints."""
    fn = dict(d["function"])
    desc = str(fn.get("description") or "")
    if len(desc) > _DESC_LONG:
        fn["description"] = _first_sentence(desc)
    params = fn.get("parameters")
    if isinstance(params, dict) and isinstance(params.get("properties"), dict):
        props = {}
        for k, v in params["properties"].items():
            if isinstance(v, dict) and len(str(v.get("description") or "")) > 100:
                v = {**v, "description": _first_sentence(v["description"], 100)}
            props[k] = v
        fn["parameters"] = {**params, "properties": props}
    return {**d, "function": fn}


# ------------------------------------------------------------------------------------------------- the router
def select_tools(goal: str, history: list | None, all_defs: list[dict], *, budget_chars: int | None = None,
                 offered_extra: set[str] | None = None, max_tools: int = MAX_TOOLS,
                 pinned: set[str] | None = None) -> RouterResult:
    """Pick the tools to OFFER for ``goal``. ``all_defs`` must already be filtered (Labs, local-only, availability).

    ``offered_extra`` names (from ``find_tools`` earlier in the same task, at most ``MAX_EXTRA``) are offered on top of
    the budgeted list. The result only narrows the offer; it never grants anything.
    """
    budget = int(budget_chars) if budget_chars else default_budget_chars()
    by_name: dict[str, dict] = {}
    for d in all_defs:
        n = d.get("function", {}).get("name")
        if n and n not in by_name:
            by_name[n] = d
    defs = list(by_name.values())
    total = len(defs)
    reasons: dict[str, str] = {}
    chosen: list[str] = []
    used_chars = 0

    def add(name: str, why: str, *, shrink: bool, limit: int | None) -> bool:
        nonlocal used_chars
        if name in reasons or name not in by_name:
            return False
        d = _compact(by_name[name]) if shrink else by_name[name]
        size = _size(d)
        if limit is not None and used_chars + size > limit:
            return False
        reasons[name] = why
        chosen.append(name)
        used_chars += size
        out_defs[name] = d
        return True

    out_defs: dict[str, dict] = {}
    for n in CORE_TOOLS:
        add(n, "core", shrink=False, limit=None)

    for n in sorted(pinned or ()):
        add(n, "pinned", shrink=False, limit=None)

    # --- rank the rest
    used_before, prev_users = _history_info(history)
    text = _norm(goal)
    idx = _index_for(defs)
    scores: dict[str, float] = {}
    why: dict[str, str] = {}

    q_tokens = _tokens(goal)
    q_weight: dict[str, float] = {}
    for t in q_tokens:
        q_weight[t] = max(q_weight.get(t, 0.0), 1.0)
    for t in _tokens(prev_users):
        q_weight.setdefault(t, 0.4)
    n_docs = max(1, len(idx.names))
    k1, b = 1.2, 0.5
    lex: dict[int, float] = {}
    for t, qw in q_weight.items():
        post = idx.postings.get(t)
        if not post:
            continue
        idf = math.log(1.0 + (n_docs - len(post) + 0.5) / (len(post) + 0.5))
        for i, nw, dw in post:
            if idx.third[i]:
                dw = min(dw, 1.0)
            tf = nw + dw
            norm = tf * (k1 + 1) / (tf + k1 * (1 - b + b * idx.dl[i] / idx.avgdl))
            lex[i] = lex.get(i, 0.0) + qw * idf * norm
    for i, s in lex.items():
        name = idx.names[i]
        if idx.third[i]:
            # a third-party description can never buy rank: name part counts, description part is capped
            name_part = sum(q_weight.get(t, 0.0) for t in set(_tokens(name)))
            s = min(s, name_part * 4.0 + _THIRD_PARTY_DESC_CAP)
            s *= 0.6
        scores[name] = s
        why[name] = "lexical"

    names_set = set(by_name)
    boosts: dict[str, float] = {}
    for rx, targets in _ALIAS_RE:
        if not rx.search(text):
            continue
        rank = 0
        for tgt in targets:
            hits = [tgt] if tgt in names_set else (sorted(fnmatch.filter(names_set, tgt)) if "*" in tgt else [])
            for h in hits:
                if is_third_party(h):
                    continue
                boosts[h] = max(boosts.get(h, 0.0), max(6.0, _ALIAS_BOOST - 1.0 * rank))
                rank += 1
    for h, boost in boosts.items():
        scores[h] = scores.get(h, 0.0) + boost
        why[h] = "alias"

    for n in names_set:
        if "_" in n and not is_third_party(n) and (n in text or n.replace("_", " ") in text):
            scores[n] = scores.get(n, 0.0) + _NAMED_BOOST
            why[n] = "named"
    for n in used_before:
        if n in names_set and n not in CORE_TOOLS:
            scores[n] = scores.get(n, 0.0) + _HISTORY_BOOST
            why.setdefault(n, "history")

    # weak lexical-only matches are noise (they burn context); keep those within reach of the best one
    best_lex = max((s for n, s in scores.items() if why.get(n) == "lexical"), default=0.0)
    floor = 0.3 * best_lex
    ranked = sorted((n for n in scores if n not in reasons and (why.get(n) != "lexical" or scores[n] >= floor)),
                    key=lambda n: (-scores[n], n))

    # --- fill the budget (core is never shrunk; everything else may be)
    for n in ranked:
        if len(chosen) >= max_tools:
            break
        add(n, why.get(n, "lexical"), shrink=True, limit=budget)

    # --- mid-task expansion from find_tools
    extra_added = 0
    for n in sorted(offered_extra or ()):
        if extra_added >= MAX_EXTRA:
            break
        if add(n, "find_tools", shrink=True, limit=None):
            extra_added += 1

    tools = [out_defs[n] for n in chosen]
    result = RouterResult(tools=tools, names=list(chosen), reasons=reasons, dropped=max(0, total - len(tools)),
                          chars=used_chars, budget=budget)
    log.info("tool router: offered %d of %d tools (%d chars of %d budget, %d via find_tools)",
             len(tools), total, used_chars, budget, extra_added)
    return result

