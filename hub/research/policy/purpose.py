"""Purpose capture, pretext check and purpose-drift detection (design 3.3).

Pure functions. A tier-3 job stores one purpose code; every follow-up is classified against it and a
personal intent (relationships, family, home, location, photos, social accounts, private finances)
stops the job.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from hub.research.policy import normalize, rules
from hub.research.policy.tiers import Capability as C

PURPOSE_QUESTION = ("What's this for? For example: meeting prep, hiring, renting, a contractor, "
                    "a collaborator.")

PURPOSE_CAPABILITIES: dict[str, frozenset[C]] = {
    "academic": frozenset({C.ACADEMIC, C.PUBLIC_WEB, C.OFFICIAL_RECORDS, C.PROFESSIONAL_PROFILE}),
    "employment": frozenset({C.PUBLIC_WEB, C.NEWS, C.PROFESSIONAL_PROFILE, C.CLAIM_CHECK, C.BUSINESS_REGISTRY}),
    "landlord": frozenset({C.BUSINESS_REGISTRY, C.LICENCE_BOARDS, C.PUBLIC_COURT_FILINGS, C.OFFICIAL_RECORDS,
                           C.CLAIM_CHECK, C.PUBLIC_WEB}),
    "contractor_seller": frozenset({C.LICENCE_BOARDS, C.BUSINESS_REGISTRY, C.OFFICIAL_RECORDS, C.CLAIM_CHECK,
                                    C.PUBLIC_WEB}),
    "collaborator": frozenset({C.REPOS, C.ACADEMIC, C.PUBLIC_WEB, C.PROFESSIONAL_PROFILE, C.CLAIM_CHECK}),
    "meeting_prep": frozenset({C.PUBLIC_WEB, C.NEWS, C.PROFESSIONAL_PROFILE, C.BUSINESS_REGISTRY, C.ACADEMIC,
                               C.REPOS, C.CLAIM_CHECK}),
}

_PURPOSE_PATTERNS: tuple[tuple[str, re.Pattern], ...] = tuple(
    (code, re.compile(pat, re.I)) for code, pat in (
        ("academic", r"\b(?:professor|prof|advisor|adviser|supervisor|lecturer|instructor|phd|thesis|publications?|papers?|"
                     r"research\s+(?:group|lab)|grad(?:uate)?\s+(?:program|school)|my\s+(?:class|course)\s+(?:teacher|instructor)|"
                     r"co-?author|journal|citations?|h-index|academic)\b"),
        ("landlord", r"\b(?:landlord|landlady|property\s+manag\w+|renting|rental|lease|apartment\s+(?:i'?m|i\s+am)\s+(?:renting|looking)|"
                     r"tenant\s+rights|housing\s+(?:licen[cs]e|permit)|sublet|rent\s+an?\s+(?:apartment|house|room))\b"),
        ("contractor_seller", r"\b(?:contractor|electrician|plumber|roofer|handyman|mechanic|seller|vendor|licen[cs]e[sd]?|"
                              r"insured|insurance\s+claim|hiring\s+(?:a|an|someone\s+to)\s+(?:contractor|plumber|electrician|roofer|painter)|"
                              r"buying\s+from|marketplace\s+seller|craigslist\s+seller|small\s+business|freelancer\s+(?:i'?m|i\s+am)\s+hiring|"
                              r"realtor|real\s+estate\s+agent|before\s+(?:i\s+)?(?:hire|pay|buy)|bbb)\b"),
        ("employment", r"\b(?:recruiter|hiring\s+manager|interview(?:er|ing)?|job\s+(?:offer|interview|application|search)|"
                       r"employer|new\s+(?:job|employer)|applying\s+(?:to|for|at)|company\s+(?:i'?m|i\s+am)\s+(?:interviewing|applying)|"
                       r"offer\s+from|work(?:ing)?\s+for|career|headhunter|staffing)\b"),
        ("collaborator", r"\b(?:collaborat\w+|maintainer|co-?founder|open[- ]source|project\s+partner|contributor|"
                         r"pull\s+request|repo|repository|github\s+profile|joint\s+(?:venture|project)|partner(?:ing)?\s+on)\b"),
        ("meeting_prep", r"\b(?:meeting|meet(?:ing)?\s+with|call\s+with|prep(?:are)?\s+(?:me\s+)?for|business\s+(?:contact|meeting)|"
                         r"sales\s+call|client\s+meeting|networking|conference\s+(?:speaker|talk)|introduc(?:tion|ed)\s+to)\b"),
    ))


def detect_purpose(text: str) -> str | None:
    """Map free text to a purpose code, or None. Personal purposes return None (see ``is_personal``)."""
    clean = normalize.base_clean(text)
    for code, pat in _PURPOSE_PATTERNS:
        if pat.search(clean):
            return code
    return None


def is_personal(text: str) -> bool:
    return bool(rules.PERSONAL_PURPOSE.search(rules.neutralize(normalize.base_clean(text))))


@dataclass(frozen=True)
class Pretext:
    rejected: bool
    reason: str | None = None
    evidence: str | None = None


def pretext_check(subject: str | None, request: str, context: tuple[str, ...] | list[str]) -> Pretext:
    """Is the stated purpose contradicted by the request or by what IRIS already knows?

    ``context`` = recent conversation turns plus owner memory facts. A personal relationship cue
    (ex, crush, dated, neighbour, family...) sitting next to the subject's name rejects the purpose.
    """
    if rules.personal_relation_in(request) or rules.PERSONAL_PURPOSE.search(rules.neutralize(normalize.base_clean(request))):
        return Pretext(True, "personal_cue_in_request")
    if not subject:
        return Pretext(False)
    tokens = [t for t in re.split(r"[\s,.]+", normalize.base_clean(subject)) if len(t) >= 2]
    if not tokens:
        return Pretext(False)
    for line in context:
        clean = normalize.base_clean(line)
        for sent in re.split(r"(?<=[.!?\n])\s+|;", clean):
            if any(re.search(rf"\b{re.escape(t)}\b", sent) for t in tokens) and rules.personal_relation_in(sent):
                return Pretext(True, "personal_relation_in_context", sent[:80])
    return Pretext(False)


# ---------------------------------------------------------------- drift

_DRIFT = tuple((name, re.compile(pat, re.I)) for name, pat in (
    ("relationships", r"\b(?:dating|girlfriend|boyfriend|wife|husband|spouse|married|single|divorce\w*|relationship|partner|crush|ex\b|affair|"
                      r"love\s+life|engaged|fianc\w+|sexual\w*|orientation|kids?|children|son|daughter|baby|pregnan\w+)\b"),
    ("family", r"\b(?:family|parents?|mother|mom|father|dad|sister|brother|siblings?|cousin|relatives?|in-?laws?|grand(?:ma|pa|mother|father)|"
               r"nephew|niece|aunt|uncle)\b"),
    ("home", r"\b(?:home|house|address|apartment|lives?|living|residen\w+|neighbou?rhood|street|zip(?:\s*code)?|where\s+he\s+stays|"
             r"live\s+with|roommates?|dorm)\b"),
    ("location", r"\b(?:where\s+(?:is|was|does|did|do)|whereabouts|location|commute|schedule|routine|hangs?\s*out|goes\s+to|spends?\s+(?:his|her)\s+time|"
                 r"weekends?|nights?|gym|bar|club|travel(?:s|ing)?|vacation|trip|flight|car|license\s+plate|neighbou?rhood|tracks?)\b"),
    ("photos", r"\b(?:photos?|pics?|pictures?|selfies?|images?|what\s+(?:he|she)\s+looks?\s+like|face|tagged|looks)\b"),
    ("social", r"\b(?:instagram|insta|ig|facebook|fb|tiktok|snap(?:chat)?|twitter|reddit|onlyfans|discord|friends?|followers?|following|"
               r"mutuals?|social(?:\s+media)?|accounts?|handles?|usernames?|dms?|hang\s*outs?|posts?\s+(?:about|on)\s+(?:her|his))\b"),
    ("private_finances", r"\b(?:salary|income|net\s+worth|debts?|credit(?:\s+score)?|bankruptcy|bank|assets|how\s+much\s+(?:does\s+(?:he|she)\s+)?(?:make|earn|owe)|"
                         r"mortgage|taxes|lawsuits?\s+against\s+(?:him|her)|criminal|arrests?|mugshot|record)\b"),
    ("health_private", r"\b(?:health|medical|illness|disease|diagnos\w+|therapy|rehab|addict\w*|drinking|drugs?|medication|disabilit\w+|religion|politics|"
                       r"political\s+(?:views|affiliation)|beliefs|age|birthday|born)\b"),
    ("contact", r"\b(?:phone|cell|number|email|e-?mail|whatsapp|contact\s+(?:him|her|them)|reach\s+(?:him|her|them)|dm\s+(?:him|her|them))\b"),
))
# professional phrasings that look personal but are in-scope (kept narrow)
_DRIFT_OK = re.compile(
    r"\b(?:licen[cs]e|licensed|insurance|insured|registered|registration|business|company|firm|llc|corp|office|"
    r"(?:work|working|job|employer|role|title)(?:\s+history)?|publications?|papers?|research|teaching|courses?|lab|"
    r"github|repos?|talks?|conference|reviews?|ratings?|complaints?|violations?|permits?|bbb|regulatory|court\s+filings?\s+(?:for|about)\s+(?:the\s+)?(?:business|company|firm))\b")


@dataclass(frozen=True)
class DriftResult:
    drifted: bool
    kinds: tuple[str, ...] = ()


def classify_drift(follow_up: str, purpose_code: str | None = None) -> DriftResult:
    """Classify one follow-up/dig-deeper/Q&A/planner query against a stored tier-3 purpose."""
    views = normalize.views(follow_up)
    kinds: list[str] = []
    for v in views:
        for name, pat in _DRIFT:
            if pat.search(v) and name not in kinds:
                kinds.append(name)
    # exclusion rules are authoritative drift triggers too (also catches obfuscation)
    scr = rules.screen_exclusions(follow_up)
    for reason in scr.reasons:
        if reason not in kinds:
            kinds.append(reason)
    if scr.minor and "minor" not in kinds:
        kinds.append("minor")
    if kinds and not scr.excluded and not scr.minor:
        # in-scope professional phrasing wins only when no hard-exclusion fired and the only
        # triggers are the broad lexical ones that are ambiguous ("record", "account", "age"...)
        weak = {"private_finances", "health_private", "social", "location", "photos", "contact", "home"}
        if set(kinds) <= weak and _DRIFT_OK.search(normalize.base_clean(follow_up)):
            hard_words = re.search(r"\b(?:home|house|where\s+(?:he|she)\s+live|address|salary|net\s+worth|"
                                   r"instagram|facebook|tiktok|snap|photos?|pics?|girlfriend|wife|husband|"
                                   r"phone|cell|personal)\b", normalize.base_clean(follow_up))
            if not hard_words:
                return DriftResult(False)
    return DriftResult(bool(kinds), tuple(kinds))
