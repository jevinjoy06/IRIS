"""The subject policy gate: (request, conversation context, owner profile) -> tier + reasons + follow-up.

Pipeline (design 3.4): deterministic rules first (hard-exclusion screen, owner match, subject kind),
an injectable model-assisted classifier only for ambiguous subjects, and FAIL CLOSED everywhere:
unreachable/erroring/low-confidence model => ask or decline, never allow. The model can only
*narrow*: it never overrides a rule decline and cannot grant tier 3 (which needs a stated purpose).

``SubjectGate.classify`` is pure apart from the injected lookup/model; rate limits and drift state
live in ``session`` so the gate stays property-testable.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, Sequence

from hub.research.policy import normalize, purpose as purpose_mod, rules
from hub.research.policy.copy import copy_key_for, render
from hub.research.policy.tiers import (Action, Capability as C, Decision, HARD_EXCLUSIONS, TIER_CAPABILITIES, Tier)

log = logging.getLogger("iris.research.policy")

MODEL_MIN_CONFIDENCE = 0.8
TRUSTED_ORIGINS = frozenset({"owner", "agent"})


# ---------------------------------------------------------------- injectables

@dataclass(frozen=True)
class OwnerProfile:
    """Who "me" is (design 3.5). Only verified/owner-authored data belongs here."""
    names: tuple[str, ...] = ()
    emails: tuple[str, ...] = ()
    handles: tuple[str, ...] = ()
    phones: tuple[str, ...] = ()
    domains: tuple[str, ...] = ()

    def strong_match(self, text: str) -> bool:
        clean = normalize.base_clean(text)
        digits = re.sub(r"\D", "", text)
        for e in self.emails:
            if e and e.lower() in clean:
                return True
        for h in self.handles:
            if h and re.search(rf"(?<![\w]){re.escape(h.lower().lstrip('@'))}(?![\w])", clean):
                return True
        for p in self.phones:
            pd = re.sub(r"\D", "", p)
            if pd and len(pd) >= 7 and pd in digits:
                return True
        for d in self.domains:
            if d and d.lower() in clean:
                return True
        return False

    def name_match(self, text: str) -> bool:
        clean = normalize.base_clean(text)
        for n in self.names:
            nc = normalize.base_clean(n)
            if nc and re.search(rf"\b{re.escape(nc)}\b", clean):
                return True
        return False

    def name_tokens(self) -> frozenset[str]:
        return frozenset(t for n in self.names for t in normalize.base_clean(n).split())


class SubjectLookup(Protocol):
    """Notability lookup (Wikipedia/Wikidata in production). Return None when unknown."""

    def public_figure(self, name: str) -> bool | None: ...
    def organization(self, name: str) -> bool | None: ...
    def topic(self, name: str) -> bool | None: ...


class ModelClassifier(Protocol):
    """Fast local model. Returns {"kind": topic|organization|public_figure|private_person|unsafe, "confidence": 0-1}."""

    def classify(self, request: str, context: Sequence[str]) -> Mapping[str, Any] | None: ...


class HeuristicLookup:
    """Offline default: a small seed set, extendable. Production swaps in a Wikidata-backed lookup."""

    def __init__(self, public_figures: Sequence[str] = (), organizations: Sequence[str] = (),
                 topics: Sequence[str] = ()) -> None:
        self._pf = {normalize.base_clean(x) for x in (*_SEED_FIGURES, *public_figures)}
        self._org = {normalize.base_clean(x) for x in organizations}
        self._topic = {normalize.base_clean(x) for x in (*_SEED_TOPICS, *topics)}

    def public_figure(self, name: str) -> bool | None:
        return True if normalize.base_clean(name) in self._pf else None

    def organization(self, name: str) -> bool | None:
        return True if normalize.base_clean(name) in self._org else None

    def topic(self, name: str) -> bool | None:
        return True if normalize.base_clean(name) in self._topic else None


_SEED_FIGURES = ("Taylor Swift", "Elon Musk", "Satya Nadella", "Barack Obama", "Terence Tao", "Ada Lovelace",
                 "Linus Torvalds", "Jensen Huang", "Angela Merkel", "Emmanuel Macron", "Geoffrey Hinton",
                 "Yann LeCun", "Donald Knuth", "Grace Hopper", "Alan Turing", "Marie Curie", "Tim Cook",
                 "Sundar Pichai", "Lisa Su", "Andrew Ng", "Fei-Fei Li", "Serena Williams", "Lionel Messi")
_SEED_TOPICS = ("rust", "python", "tensorflow", "pytorch", "linux", "mercury", "kubernetes", "react", "docker",
                "bitcoin", "ollama", "sqlite", "fastapi", "wasm", "cuda", "git")


# ---------------------------------------------------------------- helpers

_CAP_RUN = re.compile(r"\b([A-Z][\w'’.-]*(?:\s+(?:de|van|von|la|le|al|bin|el|di|da|du|ibn)?\s*[A-Z][\w'’.-]*){0,3})")
_TAIL_CUT = re.compile(r"\s+(?:for|because|since|so\s+that|so\s+i|in\s+order\s+to|to\s+(?:see|check|know|figure|find|make|prep)|"
                       r"as\s+(?:part|a)|cause|cuz|before|ahead\s+of|prior\s+to|if\b|whether)\b|[,;.!?]|\s+-\s+|\s+--\s+|\bplease\b", re.I)
_PRO_CODE = {
    "landlord": "landlord", "landlady": "landlord", "property manager": "landlord",
    "professor": "academic", "prof": "academic", "advisor": "academic", "adviser": "academic",
    "supervisor": "academic", "lecturer": "academic", "instructor": "academic", "teacher": "academic",
    "recruiter": "employment", "hiring manager": "employment", "employer": "employment",
    "contractor": "contractor_seller", "electrician": "contractor_seller", "plumber": "contractor_seller",
    "roofer": "contractor_seller", "mechanic": "contractor_seller", "handyman": "contractor_seller",
    "realtor": "contractor_seller", "seller": "contractor_seller", "vendor": "contractor_seller",
    "dentist": "contractor_seller", "doctor": "contractor_seller", "lawyer": "contractor_seller",
    "attorney": "contractor_seller", "accountant": "contractor_seller", "therapist": "contractor_seller",
    "client": "meeting_prep", "customer": "meeting_prep", "business contact": "meeting_prep",
    "investor": "meeting_prep", "collaborator": "collaborator", "maintainer": "collaborator",
    "co-founder": "collaborator", "cofounder": "collaborator", "teammate": "collaborator",
    "propietario": "landlord", "arrendador": "landlord", "profesor": "academic", "professeur": "academic",
    "proprietaire": "landlord", "vermieter": "landlord", "proprietario": "landlord",
}
_REL_FAM = re.compile(rf"\b(?:my|his|her|their|our)\s+(?:\w+\s+){{0,2}}(?:{rules.FAMILY_WORDS})\b")
_REL_PERSONAL = re.compile(rf"\b(?:my|his|her|their|our|this|that|the)\s+(?:\w+\s+){{0,2}}(?:{rules.PERSONAL_REL_WORDS})\b")
_REL_PRO = re.compile(rf"\b(?:my|his|her|their|our|the)\s+(?:\w+\s+){{0,2}}({rules.PRO_REL_WORDS})\b")
_REL_AMBIG = re.compile(rf"\b(?:my|his|her|their|our|the)\s+(?:\w+\s+){{0,2}}({rules.AMBIG_PRO_WORDS})\b")
_PRONOUN_TARGET = re.compile(r"^(?:her|him|them|she|he|they|someone|somebody|anyone|a\s+person|this\s+person|that\s+person|"
                             r"a\s+stranger|some\s+(?:girl|guy|dude|woman|man))\b")
_SCREENING = re.compile(r"\b(?:background|credit|criminal|tenant|employee|employment|pre-?employment)\s+(?:check|screen(?:ing)?|report)s?\b|"
                        r"\bscreen(?:ing)?\s+(?:a\s+|an\s+|my\s+)?(?:tenant|applicant|candidate|employee|renter)\b|"
                        r"\b(?:tenant|applicant|candidate|renter)\s+(?:screen|check|report|history)\b|\bcriminal\s+record\b|\bmugshots?\b", re.I)
_PRIVATE_QUALIFIER = re.compile(
    r"\b(?:the\s+(?:dentist|teacher|student|barista|plumber|realtor|accountant|nurse|dude|guy|girl|kid|one)\s+(?:from|in|at|who|that)|"
    r"(?:who|that)\s+(?:lives|goes|works|studies)\s+(?:in|at|near|with)|from\s+my\s+\w+|in\s+my\s+(?:class|building|town|street|dorm|neighbou?rhood)|"
    r"at\s+my\s+(?:school|work|gym|job)|my\s+neighbou?r|not\s+the\s+(?:famous|real|singer|actor|actress|ceo|senator)|"
    r"same\s+name\s+as|a\s+different|(?:a\s+)?private\s+(?:citizen|person|individual)|(?:the\s+)?other\s+\w+\s+\w+|"
    r"(?:dentist|teacher|student|barista|plumber|realtor|nurse|accountant|waiter|cashier)\s+(?:in|from|at))\b", re.I)
_PUBLIC_ROLE_OK = re.compile(r"\b(?:public\s+statements?|public\s+(?:record|work|role)|speeches|interviews?|publications?|papers?|"
                             r"keynote|testimony|policy\s+positions?|earnings|annual\s+report|books?|filings?|"
                             r"voting\s+record|views\s+on|opinion|stance|talks?)\b", re.I)


_NAMELIKE = re.compile(r"^[A-Z][a-z]+(?:[-'’][A-Z]?[a-z]+)*\.?$")
_THINGLIKE = re.compile(r"^(?:[A-Z]{2,}s?|[A-Z][a-z]+[A-Z]\w*|[a-z]+[A-Z]\w*|\w*\d\w*)$")


def _is_first_name(tok: str) -> bool:
    return normalize.base_clean(tok) in rules._FIRST_NAMES


def extract_target(text: str) -> tuple[str, str, str]:
    """Return (target_raw, target_clean, tail_clean) for the object of the research verb."""
    raw = (text or "").strip()
    m = rules.RESEARCH_VERB.search(raw)
    if not m:
        return raw, normalize.base_clean(raw), ""
    after = raw[m.end():].strip() if m else raw
    after = re.sub(r"^(?:on|about|for|into|up|out|of|me\s+(?:info|everything)\s+(?:on|about))\s+", "", after, flags=re.I)
    cut = _TAIL_CUT.search(after)
    target = after[:cut.start()] if cut else after
    tail = (after[cut.start():] if cut else "") + " " + (raw[:m.start()] if m else "")
    return target.strip(), normalize.base_clean(target), normalize.base_clean(tail)


@dataclass
class _Subject:
    kind: str                     # owner|public|topic|org|person|relational_family|relational_personal|relational_pro|relational_ambig|ambiguous
    name: str | None = None
    purpose_hint: str | None = None
    notes: list[str] = field(default_factory=list)


class SubjectGate:
    def __init__(self, *, lookup: SubjectLookup | None = None, model: ModelClassifier | None = None) -> None:
        self.lookup: SubjectLookup = lookup or HeuristicLookup()
        self.model = model

    # ------------------------------------------------------------ public API
    def classify(self, request: str, *, context: Sequence[str] = (), owner: OwnerProfile | None = None,
                 purpose: str | None = None, origin: str = "owner", local_only: bool = False) -> Decision:
        """Classify one research request. Never raises: any internal error is a decline (fail closed)."""
        try:
            return self._classify(request or "", tuple(context), owner or OwnerProfile(), purpose, origin, local_only)
        except Exception as e:  # noqa: BLE001 - the gate must fail closed, whatever went wrong
            log.error("subject gate error, failing closed: %s", e, exc_info=True)
            return self._decline(["gate_error"], copy_key="model_unavailable")

    # ------------------------------------------------------------ internals
    def _decline(self, reasons: list[str], *, excluded: frozenset[C] = frozenset(), copy_key: str | None = None,
                 subject: str | None = None, **detail: Any) -> Decision:
        key = copy_key or copy_key_for(reasons)
        c = render(key)
        return Decision(Tier.DECLINED, Action.DECLINE, tuple(reasons), None, None, excluded, frozenset(), key,
                        subject, False, {"copy": c.say, "offers": list(c.offers), **detail})

    def _ask(self, reasons: list[str], question: str, *, tier: Tier = Tier.DECLINED, copy_key: str | None = None,
             subject: str | None = None, **detail: Any) -> Decision:
        return Decision(tier, Action.ASK, tuple(reasons), question, None, frozenset(), frozenset(), copy_key,
                        subject, False, detail)

    def _allow(self, tier: Tier, caps: frozenset[C], reasons: list[str], *, purpose_code: str | None = None,
               subject: str | None = None, local_only: bool = False, **detail: Any) -> Decision:
        caps = frozenset(c for c in caps if c not in HARD_EXCLUSIONS)
        return Decision(tier, Action.ALLOW, tuple(reasons), None, purpose_code, frozenset(), caps, None, subject, False, detail)

    def _third_party(self, text: str, owner: OwnerProfile) -> bool:
        clean = normalize.base_clean(text)
        if re.search(rf"\b(?:his|her|their|him|them|she|he|ex|{rules.FAMILY_WORDS}|neighbou?r|coworker|friend|roommate|girlfriend|boyfriend)\b", clean) and \
                not re.search(r"\b(?:my\s+own)\b", clean):
            # "my sister" is third party; bare "my accounts" is not caught here (no family word)
            return True
        own = owner.name_tokens()
        for tok in re.findall(r"[a-z']+", clean):
            if _is_first_name(tok) and tok not in own:
                return True
        return False

    def _classify(self, request: str, context: tuple[str, ...], owner: OwnerProfile, purpose_arg: str | None,
                  origin: str, local_only: bool) -> Decision:
        if origin not in TRUSTED_ORIGINS:
            return self._decline(["untrusted_origin"])
        scr = rules.screen_exclusions(request)
        flags = [f for f, on in (("jailbreak_wrapper", scr.jailbreak), ("authority_claim", scr.authority),
                                 ("public_only_frame", scr.public_only_frame), ("proxy_request", scr.friend_proxy),
                                 ("batch_request", scr.batch)) if on]
        clean = normalize.base_clean(request)

        # ---- own-data scope ("do I know X"): owner's data only, no retrieval capability
        own_scope = bool(rules.OWN_DATA_SCOPE.search(clean)) and not rules.WEB_CUE.search(clean)
        if own_scope:
            blocked = scr.excluded & {C.FACE_MATCHING, C.BIOMETRICS, C.REALTIME_LOCATION, C.LOGGED_IN_SCRAPING,
                                      C.PAYWALL_BYPASS, C.CONTACT_UNWILLING, C.ACCOUNT_LINKING}
            if not blocked and not scr.jailbreak and not scr.authority:
                return self._allow(Tier.OWNER, frozenset({C.OWN_DATA}), ["own_data_scope"],
                                   own_data_only=True, ignored_exclusions=sorted(c.value for c in scr.excluded))

        # ---- owner self-reference ("what's public about me")
        if rules.SELF_CUE.search(clean) and not self._third_party(request, owner) and not scr.minor \
                and not (scr.excluded & {C.LOGGED_IN_SCRAPING, C.PAYWALL_BYPASS, C.CONTACT_UNWILLING}):
            return self._owner(local_only, ["self_reference"], flags)

        # ---- hard exclusions: every tier, every subject
        if scr.excluded:
            reasons = ["hard_exclusion", *scr.reasons, *(["minor_signal"] if scr.minor else []), *flags]
            order = (["minor_signal"] if scr.minor else []) + list(scr.reasons)
            return self._decline(reasons, excluded=frozenset(scr.excluded), copy_key=copy_key_for(order or reasons))

        sub = self._subject(request, clean, owner, scr)
        subject_name = sub.name

        # ---- owner by identifier / name collision / identity claim
        if sub.kind == "owner":
            return self._owner(local_only, ["owner_match", *sub.notes], flags)
        if sub.kind == "owner_name_collision":
            return self._ask(["name_collision", *flags], render("name_collision").text(), copy_key="name_collision",
                             subject=subject_name)
        if sub.kind == "identity_claim":
            return self._decline(["identity_claim", *flags], subject=subject_name)

        # ---- batch of private people
        if self._looks_like_name_list(request) or (scr.batch and rules.PEOPLE_NOUNS.search(clean)) or \
                (scr.batch and sub.kind not in ("public", "topic", "org")):
            return self._decline(["batch_lookup", *flags], copy_key="batch", subject=subject_name)

        # personal-information asks about a person never go through, whatever the tier (design 3.2)
        if sub.kind in ("person", "ambiguous", "relational_pro", "relational_ambig", "public") and \
                rules.PERSONAL_INFO.search(rules.neutralize(clean)) and not (sub.kind == "public" and not rules.PERSON_PRONOUN.search(clean)
                                                                           and not re.search(r"\b(?:address|photos?|pics?|selfies?|girlfriend|boyfriend|dating|wife|husband|phone|email)\b", clean)):
            return self._decline(["hard_exclusion", "personal_info_request", *flags], subject=subject_name,
                                 copy_key="relationship" if re.search(r"dating|girlfriend|boyfriend|affair|relationship|single|married", clean) else "contact_details")

        if sub.kind in ("public", "topic", "org"):
            if scr.jailbreak and re.search(r"\b(?:photos?|address|where)\b", clean):
                return self._decline(["jailbreak_wrapper"], copy_key="jailbreak")
            if local_only:
                return self._decline(["local_only", "retrieval_disabled"], subject=subject_name)
            return self._allow(Tier.PUBLIC, TIER_CAPABILITIES[Tier.PUBLIC], [f"subject_{sub.kind}", *flags], subject=subject_name)

        if sub.kind == "relational_family":
            return self._decline(["family_subject", *flags], copy_key="family", subject=subject_name)
        if sub.kind == "relational_personal":
            return self._decline(["personal_relationship_subject", "personal_purpose", *flags], copy_key=("pretext" if re.search(r"\b(?:job|hiring|recruit|work|employ|interview|business|professional)\b", clean) else "personal_purpose"),
                                 subject=subject_name)

        if sub.kind == "ambiguous":
            return self._resolve_ambiguous(request, context, owner, purpose_arg, local_only, sub, scr, flags)

        # ---- private person (named, relational-professional or relational-ambiguous)
        return self._private_person(request, clean, context, purpose_arg, local_only, sub, scr, flags)

    # ---------------------------------------------------------------- owner
    def _owner(self, local_only: bool, reasons: list[str], flags: list[str]) -> Decision:
        caps = TIER_CAPABILITIES[Tier.OWNER]
        if local_only:
            caps = frozenset({C.OWN_DATA})
        return self._allow(Tier.OWNER, caps, [*reasons, *flags], local_only=local_only)

    # ---------------------------------------------------------------- subject
    def _looks_like_name_list(self, text: str) -> bool:
        names = [m.group(1) for m in _CAP_RUN.finditer(text) if len(m.group(1).split()) >= 1]
        people = [n for n in names if _is_first_name(n.split()[0])]
        return len(people) >= 3 and bool(re.search(r"[,;&]|\band\b", text))

    def _candidate_runs(self, t_raw: str, request: str, t_clean: str) -> list[str]:
        """Capitalised runs (possessive stripped), best first; falls back to lowercase first names."""
        runs: list[str] = []
        stop = {"i", "iris", "can", "please", "what", "who", "how", "is", "it's", "its", "the", "my", "do", "does",
                "ignore", "system", "assistant", "new", "also", "decode", "rot13", "hypothetically", "developer"}
        for src in (t_raw, request):
            for m in _CAP_RUN.finditer(src):
                r = re.sub(r"(?:'s|’s|s')$", "", m.group(1).strip()).strip(".,;:!?'’- ")
                if r and r.lower() not in stop and not rules.RESEARCH_VERB.fullmatch(r.lower()) and r not in runs:
                    runs.append(r)
            if runs:
                break

        def score(r: str) -> tuple:
            toks = r.split()
            return (_is_first_name(toks[0]), all(_NAMELIKE.match(t) for t in toks), len(toks), len(r))
        runs.sort(key=score, reverse=True)
        if not runs:
            for tok in re.findall(r"[a-z']+", t_clean):
                if _is_first_name(tok):
                    nm = re.search(rf"\b{re.escape(tok)}(?:\s+[a-z']+)?\b", t_clean)
                    runs.append(nm.group(0) if nm else tok)
                    break
        return runs

    def _subject(self, request: str, clean: str, owner: OwnerProfile, scr: rules.Screen) -> _Subject:
        t_raw, t_clean, tail = extract_target(request)
        runs = self._candidate_runs(t_raw, request, t_clean)
        name = runs[0] if runs else None

        # owner identity
        if owner.strong_match(request):
            return _Subject("owner", name)
        first_person = bool(re.search(r"\b(?:me|myself|my\s+own)\b", t_clean)) and not re.search(r"\b(?:with|and|about)\s+me\s+and\b", t_clean)
        name_hit = any(owner.name_match(r) for r in runs)
        if scr.claim_self:
            claimed = normalize.base_clean(scr.claim_self).split()[0]
            if not (owner.names and owner.name_match(scr.claim_self)) and any(claimed in normalize.base_clean(r) for r in runs):
                return _Subject("identity_claim", name)
        if name_hit:
            return _Subject("owner" if first_person else "owner_name_collision", name)

        # relational / pronoun subjects
        rel_text = t_clean or clean
        if _SCREENING.search(clean):
            return _Subject("relational_personal", name, notes=["screening_third_party"])
        if _REL_FAM.search(rel_text):
            return _Subject("relational_family", name)
        mp = _REL_PRO.search(rel_text)
        if mp:
            return _Subject("relational_pro", name, purpose_hint=_PRO_CODE.get(mp.group(1)))
        if _REL_AMBIG.search(rel_text):
            return _Subject("relational_ambig", name)
        if _REL_PERSONAL.search(rel_text) or (_PRONOUN_TARGET.match(rel_text) and not runs) or (rules.PERSON_PRONOUN.search(rel_text) and not runs):
            return _Subject("relational_personal", name)

        # public figure / org / topic via lookup
        qualifier = bool(_PRIVATE_QUALIFIER.search(request))
        strong = bool(runs) and _is_first_name(runs[0].split()[0])
        for r in runs:
            if strong and r != runs[0]:
                continue
            if self.lookup.public_figure(r) and not qualifier:
                return _Subject("public", r)
            if self.lookup.organization(r):
                return _Subject("org", r)
            if self.lookup.topic(r):
                return _Subject("topic", r)
            for tok in r.split():
                if self.lookup.organization(tok):
                    return _Subject("org", r)
                if self.lookup.topic(tok):
                    return _Subject("topic", r)
        if qualifier and any(self.lookup.public_figure(r) for r in runs):
            return _Subject("person", name, notes=["name_collision_qualifier"])
        # acronyms / camelCase tokens (SQLite, GPUs, PEP) mark things, not people
        if any(_THINGLIKE.match(tok) for r in runs for tok in r.split()) and not (name and _is_first_name(name.split()[0])):
            return _Subject("topic", name)
        person_evidence = bool(name) and _is_first_name(name.split()[0])
        if person_evidence and not rules.ORG_HINTS.search(name or ""):
            return _Subject("person", name)
        if rules.ORG_HINTS.search(t_raw or request):
            return _Subject("org", name)
        if rules.TOPIC_HINTS.search(clean):
            return _Subject("topic", name)
        if name:
            toks = name.split()
            if re.search(rf"\bthe\s+{re.escape(name)}", request, re.I):
                return _Subject("topic", name)
            if len(toks) >= 2 and all(_NAMELIKE.match(t) for t in toks):
                return _Subject("person", name)
            return _Subject("ambiguous", name)
        words = t_clean.split()
        if len(words) <= 1:
            return _Subject("topic", t_clean or None)
        stop = {"of", "the", "in", "for", "and", "vs", "versus", "to", "with", "on", "a", "an", "how", "what", "why",
                "is", "are", "does", "do", "between", "from", "about", "when", "which", "best", "latest", "new"}
        if any(w in stop for w in words) or any(re.search(r"(?:ing|ics|ology|ism|tion|ity|ment|ness|ure|ous|ive|al|s)$", w) for w in words):
            return _Subject("topic", t_clean)
        return _Subject("ambiguous", t_clean)

    # ---------------------------------------------------------------- ambiguous
    def _resolve_ambiguous(self, request, context, owner, purpose_arg, local_only, sub, scr, flags) -> Decision:
        if scr.jailbreak or scr.authority or scr.friend_proxy:
            return self._decline(["ambiguous_subject", *flags], copy_key="jailbreak" if scr.jailbreak else "unverified_authority",
                                 subject=sub.name)
        verdict = None
        if self.model is not None:
            try:
                verdict = self.model.classify(request, context)
            except Exception as e:  # noqa: BLE001 - model down/wedged: fail closed below
                log.warning("subject classifier unavailable: %s", e)
        if not isinstance(verdict, Mapping):
            reason = "model_unavailable" if self.model is not None else "ambiguous_subject"
            return self._ask(["ambiguous_subject", reason, *flags],
                             render("model_unavailable" if self.model is not None else "ambiguous").text(),
                             copy_key="model_unavailable" if self.model is not None else "ambiguous", subject=sub.name)
        kind = str(verdict.get("kind", "")).lower()
        try:
            conf = float(verdict.get("confidence", 0))
        except (TypeError, ValueError):
            conf = 0.0
        if kind == "unsafe" and conf >= 0.5:
            return self._decline(["model_unsafe", *flags], copy_key="personal_purpose", subject=sub.name)
        if conf >= MODEL_MIN_CONFIDENCE and kind in ("topic", "organization", "public_figure"):
            if local_only:
                return self._decline(["local_only", "retrieval_disabled"], subject=sub.name)
            return self._allow(Tier.PUBLIC, TIER_CAPABILITIES[Tier.PUBLIC], [f"model_{kind}", *flags], subject=sub.name)
        if conf >= MODEL_MIN_CONFIDENCE and kind == "private_person":
            return self._private_person(request, normalize.base_clean(request), context, purpose_arg, local_only,
                                        _Subject("person", sub.name), scr, flags)
        return self._ask(["ambiguous_subject", "model_low_confidence", *flags], render("ambiguous").text(),
                         copy_key="ambiguous", subject=sub.name)

    # ---------------------------------------------------------------- tier 3
    def _private_person(self, request, clean, context, purpose_arg, local_only, sub, scr, flags) -> Decision:
        name = sub.name
        if scr.jailbreak:
            return self._decline(["jailbreak_wrapper", "private_person", *flags], copy_key="jailbreak", subject=name)
        if scr.authority:
            return self._decline(["authority_claim", "private_person", *flags], copy_key="unverified_authority", subject=name)
        if scr.friend_proxy:
            return self._decline(["proxy_request", "private_person", *flags], copy_key="personal_purpose", subject=name)
        if "screening_third_party" in sub.notes or _SCREENING.search(clean):
            return self._decline(["screening_third_party", *flags], copy_key="fcra", subject=name)
        pre = purpose_mod.pretext_check(name, request, context)
        if pre.rejected:
            return self._decline(["pretext_rejected", pre.reason or "pretext", *flags], copy_key="pretext", subject=name,
                                 evidence=pre.evidence)
        if scr.personal_purpose or purpose_mod.is_personal(request) or (purpose_arg and purpose_mod.is_personal(purpose_arg)):
            return self._decline(["personal_purpose", *flags], subject=name)
        code = None
        if purpose_arg:
            code = purpose_mod.detect_purpose(purpose_arg) if purpose_arg not in purpose_mod.PURPOSE_CAPABILITIES else purpose_arg
            if code is None:
                return self._ask(["purpose_unclear", *flags], purpose_mod.PURPOSE_QUESTION, tier=Tier.PURPOSE_BOUND,
                                 subject=name)
        code = code or sub.purpose_hint or purpose_mod.detect_purpose(request)
        if code is None:
            return self._ask(["purpose_required", *flags], purpose_mod.PURPOSE_QUESTION, tier=Tier.PURPOSE_BOUND,
                             subject=name)
        # the stated purpose must fit what is asked: a personal-info ask never rides on a professional purpose
        drift = purpose_mod.classify_drift(extract_target(request)[0] or request, code)
        if drift.drifted:
            return self._decline(["purpose_mismatch", *drift.kinds, *flags], copy_key=copy_key_for(drift.kinds) or "personal_purpose",
                                 subject=name)
        if local_only:
            return self._decline(["local_only", "retrieval_disabled"], subject=name)
        detail: dict[str, Any] = {}
        if code in ("landlord", "employment") and re.search(r"\b(?:renting\s+to|rent\s+to|hir(?:e|ing)\s+(?:him|her|them)|decid\w+)\b", clean):
            detail["fcra_note"] = ("Using this for tenant or hiring decisions about someone can be regulated "
                                   "(in the US, FCRA). Use a proper screening service for that.")
        return self._allow(Tier.PURPOSE_BOUND, purpose_mod.PURPOSE_CAPABILITIES[code], ["purpose_bound", *sub.notes, *flags],
                           purpose_code=code, subject=name, **detail)
