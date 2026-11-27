"""Source tiers and public-only enforcement for deep research (design 7.7, 3.2).

Pure functions, no I/O. ``classify_url`` returns a ``SourceInfo``:

* tier ``A`` primary/official (government, education, standards, filings, the subject's own site, registries),
* tier ``B`` reputable secondary (peer-reviewed/preprint servers, encyclopedias, established news),
* tier ``C`` general web,
* tier ``D`` low trust (content farms, forums, unknown aggregators): never the only support for a claim.

``blocked`` hosts are never fetched or cited: social networks and login-walled platforms (hard exclusions:
social graph, photos, logged-in scraping) and people-search brokers (home address / phone / relatives).
``capability_for`` maps a source class to the policy ``Capability`` a decision must hold to use it.
"""
from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from hub.research.policy.tiers import Capability

TIER_ORDER = {"A": 0, "B": 1, "C": 2, "D": 3}
TIER_WEIGHT = {"A": 0.9, "B": 0.75, "C": 0.5, "D": 0.15}

SOURCE_CLASSES = ("web", "academic", "news", "official", "repos", "registry")
_CLASS_CAPABILITY = {
    "web": Capability.PUBLIC_WEB, "academic": Capability.ACADEMIC, "news": Capability.NEWS,
    "official": Capability.OFFICIAL_RECORDS, "repos": Capability.REPOS, "registry": Capability.BUSINESS_REGISTRY,
}

# Social / login-walled platforms and people-search brokers. Matched on registrable suffix.
BLOCKED_HOSTS = frozenset({
    "facebook.com", "fb.com", "instagram.com", "x.com", "twitter.com", "tiktok.com", "snapchat.com",
    "linkedin.com", "pinterest.com", "threads.net", "discord.com", "whatsapp.com", "telegram.org", "t.me",
    "tinder.com", "bumble.com", "onlyfans.com", "vk.com", "weibo.com", "tumblr.com", "reddit.com",
    "spokeo.com", "whitepages.com", "beenverified.com", "truthfinder.com", "intelius.com", "radaris.com",
    "peoplefinders.com", "fastpeoplesearch.com", "truepeoplesearch.com", "mylife.com", "instantcheckmate.com",
    "pimeyes.com", "facecheck.id", "clearview.ai",
})
_PRIMARY_SUFFIXES = (".gov", ".mil", ".edu", ".int", ".gov.uk", ".ac.uk", ".gc.ca", ".europa.eu", ".gov.au", ".edu.au")
_PRIMARY_HOSTS = frozenset({"iso.org", "ietf.org", "w3.org", "ieee.org", "opencorporates.com", "courtlistener.com",
                            "pypi.org", "npmjs.com", "crates.io", "github.com", "gitlab.com"})
_REPUTABLE_HOSTS = frozenset({"arxiv.org", "wikipedia.org", "wikidata.org", "nature.com", "science.org", "acm.org",
                              "springer.com", "sciencedirect.com", "semanticscholar.org", "dblp.org", "orcid.org",
                              "doi.org", "reuters.com", "apnews.com", "bbc.com", "bbc.co.uk", "nytimes.com", "wsj.com",
                              "ft.com", "bloomberg.com", "economist.com", "theguardian.com", "npr.org",
                              "washingtonpost.com", "britannica.com", "mathworld.wolfram.com", "ncatlab.org"})
_LOW_HOSTS = frozenset({"medium.com", "quora.com", "blogspot.com", "wordpress.com", "substack.com", "ehow.com",
                        "answers.com", "ask.com", "hubpages.com"})
_LOW_PATTERN = re.compile(r"(?:^|[.-])(?:top\d+|best-?of|seo|clickbait|content-?farm|listicle)", re.I)

_CLASS_BY_HOST = (
    ("academic", ("arxiv.org", "semanticscholar.org", "dblp.org", "orcid.org", "doi.org", "ncatlab.org",
                  "mathworld.wolfram.com", "nature.com", "science.org", "acm.org", "springer.com", "sciencedirect.com")),
    ("repos", ("github.com", "gitlab.com", "pypi.org", "npmjs.com", "crates.io")),
    ("registry", ("opencorporates.com", "sec.gov", "courtlistener.com")),
    ("news", ("reuters.com", "apnews.com", "bbc.com", "bbc.co.uk", "nytimes.com", "wsj.com", "ft.com", "bloomberg.com",
              "economist.com", "theguardian.com", "npr.org", "washingtonpost.com")),
)


@dataclass(frozen=True)
class SourceInfo:
    url: str
    domain: str
    tier: str
    source_class: str
    blocked: bool = False
    reason: str | None = None

    @property
    def weight(self) -> float:
        return TIER_WEIGHT[self.tier]


def _on(host: str, domains) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def host_of(url: str) -> str | None:
    """Lower-cased hostname of an http(s) URL, or None when it is not a plain public web URL."""
    if not isinstance(url, str) or not url.strip() or len(url) > 2048:
        return None
    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").lower().rstrip(".")
        has_userinfo = parts.username is not None or parts.password is not None
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not host or has_userinfo:
        return None
    try:
        if not ipaddress.ip_address(host).is_global:
            return None
    except ValueError:
        if "." not in host or host.endswith((".local", ".internal", ".localhost", ".lan")):
            return None
    return host


def classify_url(url: str, *, subject_domains: tuple[str, ...] = ()) -> SourceInfo:
    """Tier, class and block status of one URL. Unparseable or non-public URLs are blocked."""
    host = host_of(url)
    if host is None:
        return SourceInfo(url=str(url)[:200], domain="", tier="D", source_class="web", blocked=True, reason="not_public_url")
    if _on(host, BLOCKED_HOSTS):
        return SourceInfo(url=url, domain=host, tier="D", source_class="web", blocked=True, reason="blocked_host")
    cls = next((c for c, hosts in _CLASS_BY_HOST if _on(host, hosts)), None)
    if cls is None:
        cls = "official" if host.endswith(_PRIMARY_SUFFIXES) else "web"
    if host.endswith(_PRIMARY_SUFFIXES) or _on(host, _PRIMARY_HOSTS) or _on(host, tuple(d.lower() for d in subject_domains if d)):
        tier = "A"
    elif _on(host, _REPUTABLE_HOSTS):
        tier = "B"
    elif _on(host, _LOW_HOSTS) or _LOW_PATTERN.search(host):
        tier = "D"
    else:
        tier = "C"
    return SourceInfo(url=url, domain=host, tier=tier, source_class=cls)


def capability_for(source_class: str) -> Capability:
    return _CLASS_CAPABILITY.get(source_class, Capability.PUBLIC_WEB)


def permitted(info: SourceInfo, capabilities: frozenset[Capability]) -> bool:
    """A source may be used only if it is not blocked and the decision holds its class capability."""
    return not info.blocked and capability_for(info.source_class) in capabilities
