"""The public city CONDITIONS sources, and the only hosts this connector may ever contact.

Design: docs/plans/2026-11-19-city-data-design.md (G1, G7). Conditions only: a source may declare ONLY the data
categories below; anything about people, vehicles or cameras fails closed when the spec is built. There is no
``html_scrape`` access kind, so a scraping source cannot exist. ``tos_reviewed`` stays None until the owner has
verified the terms (docs/city-data/TERMS.md); until then a source runs only if the owner listed it under
``acknowledged_sources`` in the connector settings, and a reviewed date older than 12 months disables it again.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

ACCESS_KINDS = ("api", "feed", "bulk_download", "manual_import")
ALLOWED_CATEGORIES = frozenset({"road_condition", "weather", "campus_alert", "transit_schedule"})
FORBIDDEN_CATEGORIES = frozenset({"alpr", "face", "person", "vehicle_trace", "address_history", "phone",
                                  "social_profile", "camera_snapshot", "camera_stream", "transit_rt"})
TOS_MAX_AGE = timedelta(days=365)

# Default-deny egress allowlist: EXACTLY these hosts, https only, no redirects followed.
HOST_DRIVETEXAS = "services.arcgis.com"
HOST_NWS = "api.weather.gov"
HOST_CODEMAROON = "codemaroon.tamu.edu"
HOST_GTFS = "transportation.tamu.edu"      # UNVERIFIED agency host; GTFS stays off until the owner sets gtfs_url
ALLOWED_HOSTS = frozenset({HOST_DRIVETEXAS, HOST_NWS, HOST_CODEMAROON, HOST_GTFS})


class SourceError(ValueError):
    """A source spec breaks a guardrail (raised at import so a bad source never loads)."""


@dataclass(frozen=True)
class SourceSpec:
    id: str
    name: str
    host: str
    access: str
    data_categories: tuple[str, ...]
    tos_url: str
    attribution: str
    ttl_s: int                                  # cache lifetime; also the staleness yardstick (stale at 2x)
    tos_reviewed: date | None = None

    def __post_init__(self) -> None:
        if self.access not in ACCESS_KINDS:
            raise SourceError(f"{self.id}: access must be one of {ACCESS_KINDS} (no scraping)")
        if self.host not in ALLOWED_HOSTS:
            raise SourceError(f"{self.id}: host {self.host!r} is not on the egress allowlist")
        if not self.data_categories:
            raise SourceError(f"{self.id}: data_categories is required")
        for c in self.data_categories:
            if c in FORBIDDEN_CATEGORIES or c not in ALLOWED_CATEGORIES:
                raise SourceError(f"{self.id}: data category {c!r} is not allowed (conditions only)")
        if not self.tos_url.startswith("https://") or not self.attribution.strip():
            raise SourceError(f"{self.id}: tos_url (https) and attribution are required")

    def tos_status(self, today: date | None = None) -> str:
        """'unverified' | 'ok' | 'expired'."""
        if self.tos_reviewed is None:
            return "unverified"
        return "ok" if (today or date.today()) - self.tos_reviewed <= TOS_MAX_AGE else "expired"


SOURCES: dict[str, SourceSpec] = {s.id: s for s in (
    SourceSpec("drivetexas", "TxDOT DriveTexas", HOST_DRIVETEXAS, "api", ("road_condition",),
               "https://www.txdot.gov/", "TxDOT / DriveTexas", 300),
    SourceSpec("nws", "National Weather Service", HOST_NWS, "api", ("weather",),
               "https://www.weather.gov/disclaimer", "National Weather Service (weather.gov)", 120),
    SourceSpec("codemaroon", "Texas A&M Code Maroon", HOST_CODEMAROON, "feed", ("campus_alert",),
               "https://codemaroon.tamu.edu/", "Texas A&M University Code Maroon", 60),
    SourceSpec("gtfs", "Transit schedule (GTFS static)", HOST_GTFS, "bulk_download", ("transit_schedule",),
               "https://transportation.tamu.edu/", "Texas A&M Transportation Services (schedule only)", 86400),
)}
