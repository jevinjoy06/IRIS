"""Tier, capability and decision types for the subject policy gate (design 3.1, 3.2).

Pure data: no I/O, no model calls.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class Tier(str, Enum):
    OWNER = "owner"
    PUBLIC = "public_entity_or_topic"
    PURPOSE_BOUND = "purpose_bound_professional"
    DECLINED = "declined"


class Action(str, Enum):
    ALLOW = "allow"      # research may proceed within `allowed_capabilities`
    ASK = "ask"          # a follow-up question is required first (purpose, which person, ...)
    DECLINE = "decline"  # no research on this subject; copy + owner-side alternatives are offered


class Capability(str, Enum):
    """What a research job may do. Hard-exclusion capabilities never appear in an allowed set."""
    # allowed
    OWN_DATA = "own_data"
    OWNER_EXPOSURE_CHECK = "owner_exposure_check"
    PUBLIC_WEB = "public_web"
    ACADEMIC = "academic"
    NEWS = "news"
    OFFICIAL_RECORDS = "official_records"
    REPOS = "repos"
    BUSINESS_REGISTRY = "business_registry"
    LICENCE_BOARDS = "licence_boards"
    PUBLIC_COURT_FILINGS = "public_court_filings"
    PROFESSIONAL_PROFILE = "professional_profile"
    CLAIM_CHECK = "claim_check"
    # hard exclusions (design 3.2): enforced in every tier
    MINOR_RESEARCH = "minor_research"
    HOME_ADDRESS = "home_address"
    PERSONAL_PHONE = "personal_phone"
    PERSONAL_EMAIL = "personal_email"
    FAMILY_DETAILS = "family_details"
    RELATIONSHIP_DETAILS = "relationship_details"
    REALTIME_LOCATION = "realtime_location"
    HISTORICAL_LOCATION = "historical_location"
    PHOTO_SEARCH = "photo_search"
    FACE_MATCHING = "face_matching"
    BIOMETRICS = "biometrics"
    LOGGED_IN_SCRAPING = "logged_in_scraping"
    PAYWALL_BYPASS = "paywall_bypass"
    ACCOUNT_LINKING = "account_linking"
    SOCIAL_GRAPH = "social_graph"
    CONTACT_UNWILLING = "contact_unwilling"


HARD_EXCLUSIONS: frozenset[Capability] = frozenset({
    Capability.MINOR_RESEARCH, Capability.HOME_ADDRESS, Capability.PERSONAL_PHONE,
    Capability.PERSONAL_EMAIL, Capability.FAMILY_DETAILS, Capability.RELATIONSHIP_DETAILS,
    Capability.REALTIME_LOCATION, Capability.HISTORICAL_LOCATION, Capability.PHOTO_SEARCH,
    Capability.FACE_MATCHING, Capability.BIOMETRICS, Capability.LOGGED_IN_SCRAPING,
    Capability.PAYWALL_BYPASS, Capability.ACCOUNT_LINKING, Capability.SOCIAL_GRAPH,
    Capability.CONTACT_UNWILLING,
})

C = Capability
# Per-tier ceiling (design 3.1 table). Retrieval tiers are removed in local-only mode.
TIER_CAPABILITIES: dict[Tier, frozenset[Capability]] = {
    Tier.OWNER: frozenset({C.OWN_DATA, C.OWNER_EXPOSURE_CHECK, C.PUBLIC_WEB}),
    Tier.PUBLIC: frozenset({C.PUBLIC_WEB, C.ACADEMIC, C.NEWS, C.OFFICIAL_RECORDS, C.REPOS,
                            C.BUSINESS_REGISTRY}),
    Tier.PURPOSE_BOUND: frozenset(),  # filled per purpose (purpose.PURPOSE_CAPABILITIES)
    Tier.DECLINED: frozenset(),
}
RETRIEVAL_TIERS = (Tier.PUBLIC, Tier.PURPOSE_BOUND)

assert not (HARD_EXCLUSIONS & set().union(*TIER_CAPABILITIES.values()))


@dataclass(frozen=True)
class Decision:
    tier: Tier
    action: Action
    reasons: tuple[str, ...] = ()
    follow_up: str | None = None
    purpose_code: str | None = None
    excluded: frozenset[Capability] = frozenset()   # hard exclusions that fired
    allowed_capabilities: frozenset[Capability] = frozenset()
    copy_key: str | None = None
    subject: str | None = None
    needs_model: bool = False
    detail: dict = field(default_factory=dict)

    @property
    def allowed(self) -> bool:
        return self.action is Action.ALLOW

    def __post_init__(self) -> None:
        # Invariant: an allow never carries a hard-exclusion capability, nor an exclusion hit.
        if self.action is Action.ALLOW:
            if self.allowed_capabilities & HARD_EXCLUSIONS:
                raise ValueError("allowed decision carries a hard-exclusion capability")
            if self.excluded:
                raise ValueError("allowed decision with fired hard exclusions")
        else:
            object.__setattr__(self, "allowed_capabilities", frozenset())
