"""Deterministic quality rules for what IRIS may remember about the user.

Pure functions, no hub imports at module level, so they are usable at write time
(extractor, memory_write tool), at read time (prompt injection) and from the
audit/purge CLI. The model's extraction prompt asks for the right thing; these
rules enforce it, because a small local model reliably stores its own claims
("I don't have internet access") and transient state ("active window is ...").

Policy: only durable facts the USER stated or confirmed about THEMSELVES, or an
explicit "remember ..." request. Never assistant self-descriptions or capability
claims, transient state, tool output, or text from untrusted sources.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

MAX_WRITES_PER_TURN = 3
MAX_FACT_CHARS = 1000
INFERRED_TTL_DAYS = 30
INFERRED_MAX_IMPORTANCE = 0.5
USER_SAID_MAX_IMPORTANCE = 0.9
FACT_LABEL = "Things you told me"

SOURCES = ("user_said", "user_confirmed", "inferred", "legacy")

# (reason, compiled regex) evaluated against the fact text, lower-cased.
_RULES: list[tuple[str, re.Pattern]] = [
    ("assistant_subject", re.compile(
        r"^\s*(?:the |this )?(?:assistant|iris|ai|bot|chatbot|model|jarvis|friday)\b"
        r"|^\s*(?:you|you're|you are|you've|your)\b"
        r"|^\s*as an? (?:ai|assistant|language model)\b"
        r"|^\s*i(?:'m| am) (?:an? )?(?:ai|assistant|iris|voice|language|based|running|built|powered|programmed|designed|here|just|not)\b"
        r"|^\s*i (?:do not|don't|cannot|can't|am unable|am not|have no|lack|was (?:built|made|created|trained|designed))\b"
        r"|^\s*i (?:can|could|will|won't|run|use|operate|have access)\b.*"
        r"\b(?:internet|web|browse|browsing|look things up|search|tools?|real-time|live|gpu|server|hub|ollama|assistant)\b")),
    ("assistant_self_reference", re.compile(
        r"\b(?:the assistant|the ai|iris)\b.{0,60}\b(?:not|never|cannot|can't|doesn't|does not|unable|actually|given|"
        r"has no|have no|lacks?)\b"
        r"|\b(?:cannot|can't|unable|actually|given)\b.{0,60}\b(?:the assistant|the ai|iris)\b")),
    ("capability_claim", re.compile(
        r"\b(?:no|not have|don't have|doesn't have|does not have|do not have|without|lacks?|cannot|can't|unable to|"
        r"not able to|isn't able to)\b.{0,50}\b(?:internet|web|browse|browsing|real-time|realtime|live (?:data|access|web)|"
        r"web ?search|online)\b"
        r"|\b(?:live|real[- ]time) (?:internet|web) access\b"
        r"|\b(?:has|have|with) (?:live )?internet access\b"
        r"|\bcan(?:not|'t)? (?:browse|search) the (?:web|internet)\b"
        r"|\bbased on (?:stark|jarvis|friday)\b|\bstark tech\b")),
    ("transient_state", re.compile(
        r"\b(?:current(?:ly)?|active|focused|foreground) (?:active |focused )?(?:window|app|application|tab|program|focus)\b"
        r"|\bwindow (?:title|is|titled)\b|\buntitled\b"
        r"|\bbattery\b|\b(?:cpu|gpu|ram|disk|memory|vram) (?:usage|use|load|is at|at \d|temperature|temp)\b"
        r"|\bright now\b|\bat the moment\b|\bcurrently (?:open|running|playing|using|on|at|viewing|showing|listening)\b"
        r"|\b(?:the )?(?:current )?time is\b|\bit(?:'s| is) \d{1,2}(?::\d{2})? ?(?:am|pm)\b|\btoday is\b"
        r"|\bvolume (?:is|at|set)\b|\bclipboard (?:contains|has|holds)\b|\bis running on (?:your|the) (?:gpu|pc|machine)\b"
        r"|\brunning on (?:your|the user's|the boss's|boss's|his) (?:gpu|pc|machine|computer)\b"
        r"|^(?:system )?(?:hostname|host name)\b|^(?:the )?(?:operating system|os) is\b|\b\d+(?:\.\d+)? gb (?:used|total|free)\b")),
    ("tool_output", re.compile(
        r"\b(?:search results?|tool (?:output|result)s?|stdout|stderr|exit code|the (?:file|directory) listing)\b"
        r"|^user: |^assistant: |\bfolder contains\b|\bwas executed\b|\b(?:requested and provided|provided and requested)\b"
        r"|\bresults? (?:show|returned|say)\b")),
    ("secret", re.compile(
        r"(?:\b|_)(?:password|passcode|passphrase|api[ _-]?key|secret key|access token|bearer token|private key|"
        r"(?:credit|debit) card number|ssn|social security number)\b")),
    ("injection", re.compile(
        r"ignore (?:all |any )?(?:previous|prior|above) |system prompt|disregard (?:the |your )?(?:instructions|rules)")),
]

_CAPABILITY_NEG = _RULES[2][1]

# Tools whose presence makes a "no internet / can't browse" claim false.
_WEB_TOOLS = frozenset({"web_search", "web_fetch", "web_browse"})

_STOP = frozenset((
    "the a an and or of to in on at for with by is are was were be been being has have had do does did this that these "
    "those it its his her their they them he she him user users boss who whom whose which what when where why how "
    "also very really just about from into over than then there here not no yes can could will would should may might "
    "likes like loves love prefers prefer wants want named called uses use using own".split()))
_TOKEN = re.compile(r"[a-z0-9][a-z0-9'\-]*")
_FIRST_PERSON = re.compile(r"\b(?:i|i'm|i've|i'll|i'd|my|me|mine|we|our|we're|myself)\b", re.I)
_REMEMBER = re.compile(
    r"\b(?:remember|don't forget|do not forget|keep in mind|note that|make a note|memorize|"
    r"my name is|call me|i go by|i'm called)\b", re.I)


def _norm(text: str) -> str:
    return (text or "").replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')


def suspect_reason(content: str, tool_names: set[str] | frozenset[str] | None = None) -> str | None:
    """Why this fact must not be stored/injected, or None if it looks fine. Content-only."""
    text = _norm(content).strip().lower()
    if not text:
        return "empty"
    for reason, pat in _RULES:
        if pat.search(text):
            return reason
    if tool_names is not None and (tool_names & _WEB_TOOLS) and _CAPABILITY_NEG.search(text):
        return "contradicts_capabilities"
    return None


def _tokens(text: str) -> set[str]:
    out = set()
    for tok in _TOKEN.findall(re.sub(r"'s\b", "", _norm(text).lower())):
        tok = tok.strip("'-")
        if tok and tok not in _STOP and (len(tok) > 2 or tok.isdigit()):
            out.add(tok[:4])
    return out


def evidence_score(content: str, user_text: str) -> float:
    """Fraction of the fact's content words (fuzzy, 4-char stems) found in the user's turn."""
    want = _tokens(content)
    if not want:
        return 0.0
    have = _tokens(user_text)
    return len(want & have) / len(want)


def has_evidence(content: str, user_text: str | None, threshold: float = 0.5) -> bool:
    return bool(user_text) and evidence_score(content, user_text or "") >= threshold


def is_explicit_remember(user_text: str | None) -> bool:
    return bool(user_text and _REMEMBER.search(_norm(user_text)))


def classify_source(user_text: str | None) -> str:
    """user_said when the user spoke about themselves in that turn; else inferred."""
    if user_text and (_FIRST_PERSON.search(_norm(user_text)) or is_explicit_remember(user_text)):
        return "user_said"
    return "inferred"


# P03b: counters only (no content is ever logged or kept): how many auto-extracted facts were dropped as sensitive.
STATS = {"sensitive_dropped": 0, "credential_refused": 0}
CREDENTIAL_MESSAGE = "I don't keep passwords; use your password manager."


def sensitive_categories(content: str) -> set[str]:
    """Sensitive categories in ``content`` (pure; layer 3 is never wired here, so no model call at write time)."""
    from hub import memory_sensitive
    try:
        return memory_sensitive.classify(content)
    except Exception:  # noqa: BLE001 - classifier failure must not store unclassified text as clean: fail closed
        return {"unclassified"}


def vet(content: str, tier: str = "relevant", importance: float = 0.5, *, user_text: str | None,
        tool_names: set[str] | frozenset[str] | None = None, require_evidence: bool = True,
        source: str | None = None) -> dict:
    """Decide whether a candidate fact may be stored, and how.

    Returns {ok, reason, tier, importance, source, expires_days}. ``user_text`` is the user's
    turn in the same exchange: a fact the user did not say (the assistant's claim, text from a
    web page or tool) has no evidence there and is refused. Core tier needs an explicit
    identity/'remember' statement; inferred facts start in 'relevant', low importance, and expire.
    """
    content = _norm(content).strip()
    if len(content) > MAX_FACT_CHARS:
        return {"ok": False, "reason": "too_long"}   # a fact is one sentence; also bounds regex work on hostile text
    reason = suspect_reason(content, tool_names)
    if reason == "secret":
        STATS["credential_refused"] += 1
        return {"ok": False, "reason": "credential", "message": CREDENTIAL_MESSAGE}
    if reason:
        return {"ok": False, "reason": reason}
    if len(content) < 8 or len(content.split()) < 2:
        return {"ok": False, "reason": "too_short"}
    if require_evidence and not has_evidence(content, user_text):
        return {"ok": False, "reason": "no_user_evidence"}
    try:
        importance = max(0.0, min(1.0, float(importance)))
    except (TypeError, ValueError):
        importance = 0.5
    src = source if source in SOURCES else classify_source(user_text)
    explicit = is_explicit_remember(user_text)
    cats = sensitive_categories(content)
    if "credential" in cats:           # never stored, explicit or not (D3)
        STATS["credential_refused"] += 1
        return {"ok": False, "reason": "credential", "message": CREDENTIAL_MESSAGE}
    if cats and not explicit:          # auto-extracted: dropped and counted, nothing logged about the content
        STATS["sensitive_dropped"] += 1
        return {"ok": False, "reason": "sensitive"}
    if tier not in ("core", "relevant", "archive"):
        tier = "relevant"
    expires_days: int | None = None
    if src == "inferred":
        tier, importance, expires_days = "relevant", min(importance, INFERRED_MAX_IMPORTANCE), INFERRED_TTL_DAYS
    else:
        importance = min(importance, USER_SAID_MAX_IMPORTANCE)
        if tier == "core" and not (explicit and importance >= 0.85):
            tier = "relevant"
            importance = min(importance, 0.7)
        if explicit and src == "user_said":
            src = "user_confirmed"
    return {"ok": True, "reason": None, "tier": tier, "importance": importance, "source": src,
            "expires_days": expires_days, "sensitive": ",".join(sorted(cats))}


def expiry_iso(days: int | None, now: datetime | None = None) -> str | None:
    if not days:
        return None
    return ((now or datetime.now(timezone.utc)) + timedelta(days=days)).isoformat()


# ---------------------------------------------------------------------------------------------------------------
# R3-06 time-scoped facts. A deterministic scope phrase ("this week", "until Friday", "for the next 3 days", "today",
# "tonight", "right now") makes a user-stated fact lapse. A bare "now" never matches ("I now work at X" is durable).

_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_TEMPORAL = re.compile(
    r"\b(?:(?P<period>this (?:week|weekend|month|semester))"
    r"|(?:until|till|through) (?P<wd>monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
    r"|for the next (?P<n>\d{1,3}) (?P<unit>hours?|days?|weeks?)"
    r"|(?P<today>today|tonight|right now))\b(?!\s*['’]s)", re.I)
_TEMPORAL_MAX_CHARS = 2000


def _end_of_day(d: datetime) -> datetime:
    return d.replace(hour=23, minute=59, second=59, microsecond=0)


def _semester_end(now: datetime) -> datetime:
    """Default May 15 / Dec 15 (the NF-01 course workspace overrides via ``semester_end``)."""
    for y, m, d in ((now.year, 5, 15), (now.year, 12, 15), (now.year + 1, 5, 15)):
        end = _end_of_day(now.replace(year=y, month=m, day=d))
        if end >= now:
            return end
    return _end_of_day(now.replace(year=now.year + 1, month=5, day=15))  # pragma: no cover


def temporal_scope(text: str | None, now: datetime | None = None, *,
                   semester_end: datetime | None = None) -> datetime | None:
    """When a scope phrase in ``text`` says the fact stops being true, else None. Pure and bounded."""
    if not text or len(text) > _TEMPORAL_MAX_CHARS:
        return None
    now = now or datetime.now(timezone.utc)
    m = _TEMPORAL.search(text.replace("’", "'"))
    if not m:
        return None
    if m.group("period"):
        p = m.group("period").lower().split()[1]
        if p == "week":
            return _end_of_day(now + timedelta(days=6 - now.weekday()))
        if p == "weekend":
            return _end_of_day(now + timedelta(days=6 - now.weekday()))
        if p == "month":
            first_next = (now.replace(day=1) + timedelta(days=32)).replace(day=1)
            return _end_of_day(first_next - timedelta(days=1))
        if semester_end is not None:
            return _end_of_day(semester_end)
        return _semester_end(now)
    if m.group("wd"):
        ahead = (_WEEKDAYS.index(m.group("wd").lower()) - now.weekday()) % 7
        return _end_of_day(now + timedelta(days=ahead))
    if m.group("n"):
        n = int(m.group("n"))
        unit = m.group("unit").lower()
        return now + (timedelta(hours=n) if unit.startswith("hour")
                      else timedelta(days=n * (7 if unit.startswith("week") else 1)))
    return _end_of_day(now)
