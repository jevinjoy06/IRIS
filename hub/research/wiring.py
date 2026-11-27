"""Hub-startup wiring for research: engine + live retriever + the subject gate provider.

``install`` is called once from the hub lifespan. It never raises (research is optional) and never replaces a gate
provider somebody already installed. With no ``TAVILY_API_KEY`` the retriever's search simply reports an error and
the engine says some sources could not be reached; local-only mode disables retrieval entirely.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from hub.research.audit import AuditLog
from hub.research.citations import CitationStore
from hub.research.engine import ResearchEngine
from hub.research.policy import Action, OwnerProfile, SubjectGate, guard
from hub.research.policy.limits import RateLimiter
from hub.research.policy.session import ResearchSession
from hub.research.web_retriever import WebRetriever
from hub.tools import research_tools

log = logging.getLogger("iris.research.wiring")


class SubjectGateProvider:
    """The process-wide gate: every research tool call goes through a full ``ResearchSession`` (gate, purpose,
    cool-off, rate limits, audit). One persistent ``RateLimiter`` is shared so limits and the 24 h name cool-off
    survive across calls; every decision, allow or decline, is written to the audit log."""

    def __init__(self, gate: SubjectGate | None = None, owner: OwnerProfile | None = None,
                 local_only=None, audit: AuditLog | None = None, limiter: RateLimiter | None = None) -> None:
        self.gate = gate or SubjectGate()
        self.owner = owner or OwnerProfile()
        self._local_only = local_only
        self.audit = audit
        self.limiter = limiter or RateLimiter()

    def _local_only_now(self) -> bool:
        try:
            if self._local_only is None:
                from hub.connectors import egress
                return bool(egress.local_only())
            return bool(self._local_only())
        except Exception as e:  # noqa: BLE001 - unknown: treat as local-only (no retrieval)
            log.warning("local-only check failed: %s", type(e).__name__)
            return True

    def check(self, request: str, *, purpose: str | None = None, tool: str = ""):
        session = ResearchSession(gate=self.gate, limiter=self.limiter, audit=self.audit, owner=self.owner,
                                  local_only=self._local_only_now)
        out = session.start(request)
        if out.decision.action is Action.ASK and purpose:
            out = session.provide_purpose(purpose)
        return out.decision


def install(data_dir: Path | None = None, *, retriever: Any = None, owner: OwnerProfile | None = None) -> bool:
    """Configure ``research_tools`` with a real retriever. True when installed."""
    try:
        from hub import paths
        base = Path(data_dir) if data_dir is not None else paths.data_dir()
        base.mkdir(parents=True, exist_ok=True)
        store = CitationStore(str(base / "research_citations.db"))
        audit = AuditLog(base / "research_audit.db")
        owner = owner or OwnerProfile()
        engine = ResearchEngine(retriever or WebRetriever(), store, audit=audit)
        research_tools.configure(engine=engine, owner=owner)
        if guard.get_gate_provider() is None:
            guard.set_gate_provider(SubjectGateProvider(owner=owner, audit=audit))
        return True
    except Exception as e:  # noqa: BLE001 - research is optional; never block startup
        log.warning("research not installed: %s", type(e).__name__)
        return False
