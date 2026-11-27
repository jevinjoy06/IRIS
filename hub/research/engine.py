"""Research engine: owner self-research and public topic/organisation research (plan wave 1, R07/R17 subset).

Runs only behind an ``Action.ALLOW`` ``Decision`` from the subject gate (the tools carry
``@requires_subject_gate``); this module re-checks the tier and capabilities itself and never widens them.

* ``run_topic``: tier ``public_entity_or_topic`` only. Purpose-bound private-person profiling is not built.
* ``run_self``: tier ``owner`` only. Queries come from the owner's own names, domains and handles; emails and
  phone numbers are never put in a query. Local own-data hits are returned separately, never sent anywhere.
* Local-only mode (callable ``local_only`` or a decision without a retrieval capability) disables every retriever
  tier; the result says what still works.
* Pipeline: code-built queries (each screened by the hard-exclusion rules) -> retriever -> public-only filter
  (blocked social/broker hosts, non-public URLs, paywall/login wall = "not read", capability per source class) ->
  source tiers -> claims with citations in a ``CitationStore`` -> output PII/exclusion filter for non-owner subjects.
  A claim supported only by tier D sources is withheld. No uncited claim is ever returned.
* Audit: one row per run (tier, reason codes, source domains, query count, outcome); no queries or page text.

Settings/REST/WS: none (tool surface is ``hub/tools/research_tools.py``).
"""
from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass, field
from typing import Callable, Sequence

from hub import text_safety
from hub.research import sources as src
from hub.research.audit import AuditLog
from hub.research.citations import CitationStore, canonical_url
from hub.research.policy import rules
from hub.research.policy.gate import OwnerProfile
from hub.research.policy.tiers import Action, Capability, Decision, Tier
from hub.research.retrieval import RawResult, Retriever

log = logging.getLogger("iris.research.engine")

MAX_QUERIES = 6
PER_QUERY_LIMIT = 8
MAX_CLAIMS = 12
CLAIM_CHARS = 300
LOCAL_ONLY_NOTE = ("Local-only mode is on, so I can't search the web. Your own data on this machine still works; "
                   "turn local-only off to research public sources.")

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE = re.compile(r"(?<!\w)(?:\+?\d{1,3}[\s.-]?)?(?:\(\d{3}\)|\d{3})[\s.-]?\d{3}[\s.-]?\d{4}(?!\d)")
_ADDRESS = re.compile(r"\b\d{1,6}\s+(?:[A-Z][\w.]*\s+){1,4}(?:St|Street|Ave|Avenue|Rd|Road|Blvd|Boulevard|Ln|Lane|Dr|Drive|Ct|Court|Way)\b\.?")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_STRIP_TRAIL = re.compile(r"\s+")


def redact_pii(text: str) -> str:
    """Output PII filter for third-party subjects: emails, phone numbers, street addresses."""
    return _ADDRESS.sub("[address removed]", _PHONE.sub("[phone removed]", _EMAIL.sub("[email removed]", text)))


@dataclass
class Finding:
    text: str
    confidence: float
    source_ids: tuple[int, ...]


@dataclass
class ResearchResult:
    ok: bool
    mode: str
    subject: str
    job_id: str
    retrieval: str = "ran"            # ran | disabled_local_only | disabled_no_capability | not_configured | refused
    findings: list[Finding] = field(default_factory=list)
    sources: list[dict] = field(default_factory=list)
    not_read: list[dict] = field(default_factory=list)
    withheld: list[dict] = field(default_factory=list)
    own_data: list[str] = field(default_factory=list)
    queries_sent: int = 0
    note: str = ""
    report: str = ""

    def to_dict(self) -> dict:
        return {"ok": self.ok, "mode": self.mode, "subject": self.subject, "job_id": self.job_id,
                "retrieval": self.retrieval, "note": self.note, "queries_sent": self.queries_sent,
                "findings": [{"text": f.text, "confidence": f.confidence,
                              "citations": [f"S{i}" for i in f.source_ids]} for f in self.findings],
                "sources": self.sources, "not_read": self.not_read, "withheld": self.withheld,
                "own_data": self.own_data, "report": self.report}


def _first_sentence(text: str) -> str:
    text = _STRIP_TRAIL.sub(" ", text_safety.strip(text or "")).strip()
    return _SENTENCE_END.split(text, maxsplit=1)[0][:CLAIM_CHARS].strip()


def _norm_claim(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", text.lower()).strip()


def _query_ok(query: str) -> bool:
    return not rules.screen_exclusions(query).excluded


def topic_queries(subject: str) -> list[str]:
    s = subject.strip()
    return [s, f"{s} overview", f"{s} official site", f"{s} documentation", f"{s} history"][:MAX_QUERIES]


def self_queries(owner: OwnerProfile) -> list[str]:
    """Owner-side queries from verified names, domains and handles only (never email or phone)."""
    qs: list[str] = []
    for n in owner.names:
        qs += [f'"{n}"']
    qs += [f'"{h.lstrip("@")}"' for h in owner.handles] + [d for d in owner.domains]
    return list(dict.fromkeys(q for q in qs if q.strip()))[:MAX_QUERIES]


class ResearchEngine:
    def __init__(self, retriever: Retriever | None, store: CitationStore, *, audit: AuditLog | None = None,
                 local_only: Callable[[], bool] | None = None) -> None:
        self.retriever = retriever
        self.store = store
        self.audit = audit
        self._local_only = local_only or _default_local_only

    # ------------------------------------------------------------------ public
    async def run_topic(self, subject: str, decision: Decision) -> ResearchResult:
        job = uuid.uuid4().hex[:12]
        res = ResearchResult(ok=False, mode="topic", subject=subject, job_id=job)
        if decision.action is not Action.ALLOW or decision.tier is not Tier.PUBLIC:
            return self._refuse(res, "topic research needs a public topic, organisation or public figure")
        return await self._run(res, decision, topic_queries(subject), self_mode=False)

    async def run_self(self, decision: Decision, owner: OwnerProfile, own_data: Sequence[str] = ()) -> ResearchResult:
        job = uuid.uuid4().hex[:12]
        res = ResearchResult(ok=False, mode="self", subject="owner", job_id=job)
        if decision.action is not Action.ALLOW or decision.tier is not Tier.OWNER:
            return self._refuse(res, "self research is for the verified owner only")
        res.own_data = [str(x)[:CLAIM_CHARS] for x in own_data][:20]
        return await self._run(res, decision, self_queries(owner), self_mode=True, own_domains=tuple(owner.domains))

    # ------------------------------------------------------------------ internals
    def _refuse(self, res: ResearchResult, note: str) -> ResearchResult:
        res.retrieval, res.note = "refused", note
        return res

    def _local_only_now(self) -> bool:
        try:
            return bool(self._local_only())
        except Exception as e:  # noqa: BLE001 - cannot tell: fail closed
            log.warning("local-only check failed: %s", type(e).__name__)
            return True

    async def _run(self, res: ResearchResult, decision: Decision, queries: list[str], *, self_mode: bool,
                   own_domains: tuple[str, ...] = ()) -> ResearchResult:
        caps = decision.allowed_capabilities
        classes = [c for c in src.SOURCE_CLASSES if src.capability_for(c) in caps]
        if self._local_only_now():
            res.retrieval, res.note, res.ok = "disabled_local_only", LOCAL_ONLY_NOTE, True
            return self._finish(res, decision, [])
        if not classes:
            res.retrieval, res.ok = "disabled_no_capability", True
            res.note = "This request has no web source classes allowed, so nothing was searched."
            return self._finish(res, decision, [])
        if self.retriever is None:
            res.retrieval, res.note = "not_configured", "No retrieval backend is configured, so nothing was searched."
            return self._finish(res, decision, [])
        if self_mode:
            classes = ["web"]

        seen_urls: set[str] = set()
        raw: list[tuple[RawResult, src.SourceInfo]] = []
        for q in queries:
            if not _query_ok(q):
                res.withheld.append({"what": "query", "reason": "hard_exclusion"})
                continue
            for cls in classes:
                try:
                    results = await self.retriever.search(q, source_class=cls, limit=PER_QUERY_LIMIT)
                except Exception as e:  # noqa: BLE001 - one failing backend must not sink the run
                    log.warning("retriever failed: %s", type(e).__name__)
                    res.note = "Some sources could not be reached."
                    continue
                res.queries_sent += 1
                for r in results:
                    info = src.classify_url(r.url, subject_domains=own_domains)
                    key = canonical_url(r.url) if info.domain else r.url
                    if key in seen_urls:
                        continue
                    seen_urls.add(key)
                    if info.blocked:
                        res.withheld.append({"what": "source", "domain": info.domain or "invalid", "reason": info.reason})
                        continue
                    if not (src.permitted(info, caps) or (self_mode and Capability.PUBLIC_WEB in caps)):
                        res.withheld.append({"what": "source", "domain": info.domain, "reason": "class_not_allowed"})
                        continue
                    if not r.readable:
                        res.not_read.append({"domain": info.domain, "tier": info.tier, "url": canonical_url(r.url),
                                             "snippet": redact_pii(_first_sentence(r.snippet)) if not self_mode else _first_sentence(r.snippet),
                                             "reason": "paywall_or_login_wall"})
                        continue
                    raw.append((r, info))
        self._bind(res, raw, self_mode=self_mode)
        res.ok = True
        return self._finish(res, decision, [i.url for _, i in raw])

    def _bind(self, res: ResearchResult, raw: list[tuple[RawResult, src.SourceInfo]], *, self_mode: bool) -> None:
        groups: dict[str, list[tuple[str, RawResult, src.SourceInfo]]] = {}
        for r, info in raw:
            text = _first_sentence(r.snippet) or _first_sentence(r.text)
            if not text:
                continue
            if not self_mode:
                text = redact_pii(text)
                if rules.screen_exclusions(text).excluded:
                    res.withheld.append({"what": "claim", "domain": info.domain, "reason": "hard_exclusion_in_output"})
                    continue
            groups.setdefault(_norm_claim(text), []).append((text, r, info))
        ranked = sorted(groups.values(), key=lambda g: (min(src.TIER_ORDER[i.tier] for _, _, i in g), -len(g)))
        for g in ranked:
            if len(res.findings) >= MAX_CLAIMS:
                break
            if all(i.tier == "D" for _, _, i in g):
                res.withheld.append({"what": "claim", "domain": g[0][2].domain, "reason": "low_trust_only"})
                continue
            ids: list[int] = []
            domains: set[str] = set()
            for _, r, info in sorted(g, key=lambda x: src.TIER_ORDER[x[2].tier]):
                s = self.store.add_source(res.job_id, r.url, domain=info.domain, tier=info.tier, title=r.title, snippet=_first_sentence(r.snippet))
                if s.id not in ids:
                    ids.append(s.id)
                domains.add(info.domain)
            best = max(i.weight for _, _, i in g)
            conf = min(0.95, best + 0.05 * (len(domains) - 1))
            claim = self.store.add_claim(res.job_id, g[0][0], ids, conf)
            res.findings.append(Finding(claim.text, round(conf, 2), claim.source_ids))
        res.sources = [{"id": f"S{s.id}", "url": s.url, "domain": s.domain, "tier": s.tier, "title": s.title}
                       for s in self.store.sources(res.job_id)]
        res.report = self.store.render(res.job_id)

    def _finish(self, res: ResearchResult, decision: Decision, urls: list[str]) -> ResearchResult:
        if self.audit is not None:
            try:
                self.audit.record(tier=decision.tier.value, action="allow", pillar="owner_self" if res.mode == "self" else "deep_search",
                                  reasons=[f"retrieval_{res.retrieval}"], sources=[s["url"] for s in res.sources] or urls,
                                  egress=["web"] if res.queries_sent else [], queries_sent=res.queries_sent,
                                  outcome="completed" if res.ok else res.retrieval)
            except Exception as e:  # noqa: BLE001 - audit failure must be visible but must not drop the result
                log.error("research audit write failed: %s", e)
                res.note = (res.note + " (audit write failed)").strip()
        return res


def _default_local_only() -> bool:
    from hub.connectors import egress
    return egress.local_only()
