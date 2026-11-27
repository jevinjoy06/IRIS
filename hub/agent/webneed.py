"""Deterministic knowledge of when a request needs LIVE web data.

Small local models sometimes decide "I have no internet" on their own (a real
session: "how is the weather today" -> "I can't fetch live weather data", then
"Tavily isn't connected" - all false). This module is the code-level backstop:
triage routes such requests to the agent, the agent loop forces one web_search
before a refusal can stand, and the availability/status text is derived from
the real registry/config rather than from the model's imagination.
"""
from __future__ import annotations

import os
import re

from hub.persona import lines

# Text form names the setting (the owner may need it); the speech form never does (lines.py).
NOT_CONFIGURED_MSG = lines.variants("web.not_configured.first")[0].text
_ASKED: "dict[str, bool]" = {}


def not_configured(session_id: str | None = None) -> tuple[str, str]:
    """(text, speech) for "web search isn't set up": the full line with one offer the first time in a session, then short."""
    first = not session_id or session_id not in _ASKED   # no session: nothing to remember, say the full line
    if session_id:
        if len(_ASKED) > 500:
            _ASKED.clear()
        _ASKED[session_id] = True
    ln = lines.say("web.not_configured.first" if first else "web.not_configured.again", session_id=session_id)
    return ln.text, ln.speech

_CURRENT = re.compile(
    r"\b(weather|forecast|temperature outside|is it (raining|snowing|going to rain)|"
    r"news|headlines?|latest|breaking|price of|prices?|how much (is|does|are)|stocks?|"
    r"exchange rate|bitcoin|btc|ethereum|crypto|"
    r"scores?|who won|who is winning|game last night|match last night|"
    r"this (week|weekend)|tonight|tomorrow'?s (weather|forecast)|"
    r"(opening|closing) (hours|time)|showtimes?|schedule for|release date|"
    r"traffic|flight status|trending)\b", re.IGNORECASE)
_TODAY = re.compile(r"\b(today|tonight|yesterday|last night)\b.*\b(weather|news|game|match|score|price|stock|results?)\b|"
                    r"\b(weather|news|game|match|score|price|stock|results?)\b.*\b(today|tonight|yesterday|last night)\b",
                    re.IGNORECASE)
_EXPLICIT = re.compile(
    r"\b(search|google|look up|lookup|look online|check online|find online|browse)\b.*\b(web|online|internet|google)\b|"
    r"\b(search|google)\s+(the\s+)?(web|internet|online)\b|\b(search|google|look up)\s+(for|up)\b|"
    r"\bweb search\b|\btavily\b|\bon the (web|internet)\b",
    re.IGNORECASE)
# The user arguing that IRIS HAS web access ("you should, i gave you tavily").
_PUSHBACK = re.compile(
    r"\b(tavily|web search|internet|search (it|the web|online)|google it|look it up|look that up|"
    r"you (can|should|could|do) (have|search|look)|i gave you)\b", re.IGNORECASE)
_REFUSAL = re.compile(
    r"\b(no|don'?t have|do not have|without|lack|can'?t (access|reach|fetch|look up|search|get)|"
    r"cannot (access|reach|fetch|look up|search)|couldn'?t|unable to|isn'?t connected|not connected)\b"
    r"[^.]*\b(internet|real-?time|live|online|web|tavily|weather|search)|"
    r"\btavily\b[^.]*\b(isn'?t|not|can'?t|cannot|unavailable)\b", re.IGNORECASE)
_STRIP = re.compile(r"^\s*(?:hey iris[,. ]*|iris[,. ]*)?(?:please\s+)?(?:can you\s+)?"
                    r"(?:search (?:the )?(?:web|internet|online)(?: for)?|google|look up|look online for)\s+",
                    re.IGNORECASE)


_PAGE_HOST = re.compile(
    r"(?:https?://\S+|\b(?:[a-z0-9-]+\.)+(?:com|org|net|io|dev|edu|gov|ai|app|co|info|me|us|uk|ca|de)\b)",
    re.IGNORECASE)
_PAGE_INTENT = re.compile(
    r"\b(what'?s|what is|what does|what do|show|read|open|summari[sz]e|fetch|check|visit|go to|"
    r"look at|tell me about|contents? of|says?|on)\b", re.IGNORECASE)


def mentions_page(text: str) -> bool:
    """A request to read a specific page ("what's on example.com", "summarize https://..."):
    always a web task, so triage can skip its model call (a whole model round, and a possible
    model swap, for a decision the text already makes)."""
    t = (text or "").strip()
    return bool(t) and len(t) <= 300 and bool(_PAGE_HOST.search(t)) and bool(_PAGE_INTENT.search(t))


# LR-3: asks about boss's own machine/data or plain computation are never "current web info".
_LOCAL_ASK = re.compile(
    r"\bmy\s+(?:\w+\s+)?(?:repo|repos|repository|calendar|agenda|files?|folders?|projects?|laptop|pc|computer|"
    r"phone|code|desktop|documents?|downloads?|inbox|emails?|messages?|texts?|clipboard|screen|logs?|machine)\b|"
    r"\b(?:on|in|from) (?:my|this|the) (?:laptop|pc|computer|machine|repo|project|folder|desktop|phone)\b|"
    r"\b(?:text messages?|commits?|remind me|set (?:a )?(?:timer|reminder)|these \w+|average|"
    r"\d+(?:\.\d+)?\s*%\s*of|\bof \d+\b|\w+\.(?:xlsx?|csv|docx?|txt|pdf|py|json|md))\b|"
    r"\w+\.(?:xlsx?|csv|docx?|txt|pdf|py|json|md)\b", re.IGNORECASE)
_URL = re.compile(r"https?://\S+|\bwww\.\S+", re.IGNORECASE)


def needs_web(text: str) -> bool:
    """True when ``text`` asks for current/online information or explicit web search."""
    t = (text or "").strip()
    if not t:
        return False
    if _EXPLICIT.search(t):
        return True
    t = _URL.sub(" ", t)                     # a host that merely contains "news" is not a news request
    if _LOCAL_ASK.search(t):
        return False
    return bool(_CURRENT.search(t) or _TODAY.search(t))


def is_pushback(text: str) -> bool:
    t = (text or "").strip()
    return bool(t) and len(t) <= 160 and bool(_PUSHBACK.search(t))


def refusal_followup(text: str, recent: list[dict] | None) -> bool:
    """A short follow-up ('why not?', 'you should, I gave you tavily') right after IRIS refused a web
    lookup, or one arguing IRIS has web access while the conversation was about a web need."""
    if not recent:
        return is_pushback(text) and needs_web(text)
    last_assistant = next((str(m.get("content", "")) for m in reversed(recent)
                           if m.get("role") == "assistant"), "")
    prior_user = [str(m.get("content", "")) for m in recent if m.get("role") == "user" and not m.get("derived")]
    web_context = any(needs_web(u) for u in prior_user[-3:]) or needs_web(text)
    refused = bool(_REFUSAL.search(last_assistant))
    short = len((text or "").split()) <= 14
    return web_context and ((refused and short) or is_pushback(text))


def search_query(goal: str, history: list[dict] | None = None) -> str:
    """Query for a forced search: the user's own words minus 'search the web for';
    for a pushback/follow-up, the earlier request that actually asked for data."""
    g = (goal or "").strip()
    if not needs_web(g) or (is_pushback(g) and not _CURRENT.search(g)):
        for m in reversed(history or []):
            c = str(m.get("content", ""))
            if m.get("role") == "user" and not m.get("derived") and needs_web(c) and not is_pushback(c):
                return _STRIP.sub("", c.strip()).strip(" ?.!") or c
    return _STRIP.sub("", g).strip(" ?.!") or g


def refuses_web(answer: str) -> bool:
    """The answer claims no internet / no search ability."""
    return bool(_REFUSAL.search(answer or ""))


def configured() -> bool:
    return bool(os.environ.get("TAVILY_API_KEY", "").strip())


def available(tool_names: set[str] | None = None) -> bool:
    """web_search is both offered to the model and has a key behind it."""
    if tool_names is not None and "web_search" not in tool_names:
        return False
    return configured()


def status_line(tool_names: set[str] | None = None) -> str:
    """Dynamic one-liner for the capability summary."""
    offered = tool_names is None or "web_search" in tool_names
    if offered and configured():
        return ("- You HAVE internet access: live web search (Tavily): connected. For anything current "
                "(weather, news, prices, scores, schedules, events after your training) you MUST call "
                "web_search first; web_fetch reads a page or URL. Never claim you lack internet, live "
                "data or Tavily.")
    return ("- Live web search: NOT set up (no Tavily key). For anything current say you can't search the web yet "
            "because the Tavily key isn't set up, offer once per conversation to walk him through it, and say you "
            "can still read a link he gives you. Never say you have no internet.")


# --------------------------------------------------------------------------- knowledge questions
#
# BUG-32/33: a stable-knowledge question ("how tall is it?" right after "what's the tallest
# mountain?", "how do I reverse a Python list?") has nothing to look up and nothing to run: the
# answer is in the model's head or in the last turn. Sending it down the agent path produced a
# failing web lookup, or a tool run whose output came back as mangled code.

# Anything that points at the user's machine/files/live world, or asks to DO something.
_LOCAL_OR_ACTION = re.compile(
    r"\b(my|mine|this (?:file|folder|directory|machine|pc|computer|project|repo|script|code|error)|these|"
    r"on (?:my|the) (?:pc|computer|machine|disk|desktop)|run|execute|launch|open|install|download|delete|"
    r"remove|rename|move|copy|save|write (?:it )?to|create (?:a )?file|file|folder|directory|clipboard|screen|"
    r"screenshot|window|process|command|terminal|shell|powershell|cmd|use python to|using python to|"
    r"with python to|calculate|compute|convert|timer|remind|schedule|notify|send|email|"
    r"in (?:my|the) (?:repo|project|folder)|here)\b", re.IGNORECASE)
_CODE_TOPIC = re.compile(
    r"\b(python|javascript|typescript|java|c\+\+|c#|rust|golang|go lang|kotlin|swift|ruby|php|sql|bash|regex|"
    r"html|css|react|node|json|yaml|git|list|array|string|dict|dictionary|tuple|set|loop|function|class|"
    r"variable|recursion|algorithm|syntax|boolean|integer|sort|reverse|slice|lambda|decorator|iterator|"
    r"generator|comprehension|async|await|promise|pointer|compile|debug|stack trace|exception)\b", re.IGNORECASE)
_QUESTION_START = re.compile(
    r"^\W*(?:hey iris[,. ]*|iris[,. ]*)?(?:please\s+)?(?:can you\s+|could you\s+)?(?:quickly\s+)?"
    r"(?:how (?:do|can|would|should|could|does) (?:i|you|we|one|a|an|the)\b|how to\b|how (?:does|do|is|are)\b|"
    r"what(?:'s| is| are| does| do)\b|why (?:does|do|is|are|would)\b|explain\b|show me (?:how|an? )|"
    r"give me an example|write (?:me )?(?:an? )?(?:short )?(?:\w+ )?(?:function|snippet|one-liner|loop|regex|query|script)|"
    r"reverse|sort|flatten|merge|split|join|slice|concatenate|iterate|loop through|convert a|difference between|"
    r"which is (?:better|faster)|is it (?:possible|true))", re.IGNORECASE)
# Words that mean the answer is about NOW or a place/person's changing facts.
_LIVE_WORDS = re.compile(
    r"\b(now|currently|right now|today|tonight|latest|newest|recent|this year|record|current|so far|still|"
    r"as of|update[ds]?|price|cost|worth|population)\b", re.IGNORECASE)
_PRONOUN = re.compile(r"\b(it|its|that|this|they|them|their|he|she|his|her|there|those|these|one)\b", re.IGNORECASE)
_FOLLOWUP_Q = re.compile(
    r"^\W*(?:and\s+|so\s+|ok(?:ay)?\W+)?(?:how|what|where|when|who|why|which)\b|\b(?:is|are|was|does|did|can) (?:it|that|he|she|they)\b",
    re.IGNORECASE)


_FACT_START = re.compile(r"^\W*(?:what(?:'s| is| are| was| temperature)\b|who (?:wrote|invented|discovered|painted|founded|composed)\b|define\b)", re.IGNORECASE)
_FACT_TOPIC = re.compile(r"\b(capital|boil(?:s|ing)?|freez(?:e|es|ing)|melt(?:s|ing)?|complexity|mutex|semaphore|entropy|wrote|author|invented|discovered|define|definition)\b", re.IGNORECASE)


def is_knowledge_question(text: str) -> bool:
    """A coding / general-knowledge question that needs no tool: answer it directly."""
    t = (text or "").strip()
    if not t or len(t) > 240 or needs_web(t) or _LOCAL_OR_ACTION.search(t):
        return False
    if _FACT_START.search(t) and _FACT_TOPIC.search(t) and not _LIVE_WORDS.search(t):
        return True  # FQ-17: stable facts ("capital of Australia", "who wrote ...", "what is a mutex")
    if not _QUESTION_START.search(t):
        return False
    return bool(_CODE_TOPIC.search(t))


def knowledge_followup(text: str, recent: list[dict] | None) -> bool:
    """A short follow-up that refers back to what IRIS just answered ("how tall is it?" after "what's the
    tallest mountain?"), where nothing in either message asks for current information or an action."""
    t = (text or "").strip()
    if not t or len(t.split()) > 12 or not recent or needs_web(t) or _LIVE_WORDS.search(t) or _LOCAL_OR_ACTION.search(t):
        return False
    if is_pushback(t) or not (_PRONOUN.search(t) and _FOLLOWUP_Q.search(t)):
        return False
    msgs = [m for m in recent if m.get("role") in ("user", "assistant") and not m.get("derived")]
    if len(msgs) < 2 or msgs[-1].get("role") != "assistant":
        return False
    if msgs[-1].get("route") != "reply":
        return False                       # LR-4: only after a turn that really took the tool-free reply path
    last_answer = str(msgs[-1].get("content", ""))
    if refuses_web(last_answer) or not last_answer.strip():
        return False                       # IRIS just refused/failed: handled by refusal_followup
    prior_user = next((str(m.get("content", "")) for m in reversed(msgs[:-1]) if m.get("role") == "user"), "")
    if not prior_user or needs_web(prior_user) or _LIVE_WORDS.search(prior_user) or _LOCAL_OR_ACTION.search(prior_user):
        return False
    return True
