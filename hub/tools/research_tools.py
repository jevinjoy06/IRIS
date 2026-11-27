"""research_topic / research_self: cited public-source research behind the subject policy gate.

Both handlers carry ``@requires_subject_gate`` (the registry refuses research-looking tools without it). The gate
decides whether the request may run at all; ``hub.research.engine`` then re-checks the tier. No retriever is wired
by default (``hub.research.retrieval.set_retriever``), so the tools report "not configured" instead of touching the
network. Results are third-party text and are flagged untrusted (source 'web').

* ``research_topic``: public topics, organisations and public figures only. Private individuals are declined by the
  gate; hard exclusions (addresses, phones, family, location, photos, social graph, minors) stand in every tier.
* ``research_self``: the verified owner's own public footprint, from owner-configured names/domains/handles.
"""
from __future__ import annotations

import json
import logging

from hub.research.citations import CitationStore
from hub.research.engine import ResearchEngine
from hub.research.policy import OwnerProfile
from hub.research.policy.guard import requires_subject_gate
from hub.research.policy.tiers import Decision
from hub.research.retrieval import get_retriever
from hub.tools.web_fetch import mark_untrusted

log = logging.getLogger("iris.research.tools")

RESEARCH_TOOL_NAMES = ("research_topic", "research_self")

_engine: ResearchEngine | None = None
_owner: OwnerProfile = OwnerProfile()
_own_data = None   # callable () -> list[str] of local own-data lines, or None


def configure(*, engine: ResearchEngine | None, owner: OwnerProfile | None = None, own_data=None) -> None:
    """Install the engine (and the owner profile / local own-data provider). ``engine=None`` disables the tools."""
    global _engine, _owner, _own_data
    _engine, _owner, _own_data = engine, owner or OwnerProfile(), own_data


def _engine_or_error() -> ResearchEngine | str:
    if _engine is None:
        return json.dumps({"ok": False, "error": "Research is not set up on this hub yet (no store configured)."})
    if _engine.retriever is None:
        _engine.retriever = get_retriever()
    return _engine


def _out(result: dict) -> dict:
    return mark_untrusted(result, source="web")


@requires_subject_gate("research_topic")
async def research_topic(tool_input: dict, subject_decision: Decision | None = None):
    eng = _engine_or_error()
    if isinstance(eng, str):
        return eng
    if subject_decision is None:
        return {"ok": False, "error": "no gate decision"}
    subject = (subject_decision.subject or tool_input.get("query") or "").strip()[:200]
    return _out((await eng.run_topic(subject, subject_decision)).to_dict())


@requires_subject_gate("research_self")
async def research_self(tool_input: dict, subject_decision: Decision | None = None):
    eng = _engine_or_error()
    if isinstance(eng, str):
        return eng
    if subject_decision is None:
        return {"ok": False, "error": "no gate decision"}
    try:
        own = list(_own_data()) if _own_data else []
    except Exception as e:  # noqa: BLE001 - own-data is optional; say so rather than fail the run
        log.warning("own-data provider failed: %s", type(e).__name__)
        own = []
    return _out((await eng.run_self(subject_decision, _owner, own)).to_dict())


HANDLERS = {"research_topic": research_topic, "research_self": research_self}


async def run(name: str, tool_input: dict):
    """Dispatch entry: returns a dict, or the gate's denial/err JSON string decoded to a dict."""
    res = await HANDLERS[name](tool_input)
    return json.loads(res) if isinstance(res, str) else res


TOOL_DEFINITIONS = [
    {"type": "function", "function": {
        "name": "research_topic",
        "description": "Cited research on a public topic, organisation or public figure from public web sources, ranked by "
                       "source tier. Never researches private individuals, and never returns addresses, phones, family, "
                       "location or photos.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "The topic, organisation or public figure to research"}},
            "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "research_self",
        "description": "What is publicly findable about the owner (boss), from the owner's own names, domains and handles, "
                       "with cited sources, plus what IRIS holds locally. Owner only.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "What to check, e.g. 'what's public about me'"}},
            "required": ["query"]}}},
]
