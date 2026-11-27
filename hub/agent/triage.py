"""Triage: decide whether a message is plain conversation or a task.

One fast-role JSON call replaces the old keyword tables (``_KEYWORD_TO_TOOL``,
``_NO_TOOL_PATTERNS``): a small model judges intent far better than regexes,
and it generalizes to requests nobody anticipated. The failure mode is
asymmetric — treating a task as chat makes IRIS fabricate, treating chat as a
task just costs one agent round — so every doubt and every error resolves to
``task``.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from hub import models
from hub.agent import repair, webneed

log = logging.getLogger("iris.triage")

NEED_HINTS = (
    "clipboard", "system", "files", "web", "shell", "apps", "memory", "schedule",
    "screen", "python", "notify", "time", "math",
)

_SYSTEM = f"""You route messages for a voice assistant that runs on the user's PC and has tools
(shell commands, files, clipboard, system stats, open apps/windows, web search/fetch, Python,
timers, schedules, notifications, screenshots, long-term memory).

Classify the user's latest message:
- "reply": pure conversation the assistant can answer well from general knowledge or the
  conversation itself: greetings, thanks, opinions, jokes, explanations of general concepts,
  questions about the assistant itself, follow-up chat about something already answered,
  venting or complaining (about a person, a thing or a day: "this stupid build keeps failing",
  "my wifi is garbage today", "ugh, this thing again") when he is not asking for anything,
  one-word noises ("uh", "hmm"), "never mind", and the user correcting or
  adding a fact in passing (it is information for the assistant, not a request for data).
  EXCEPTION: asking to forget/correct something already saved ("forget that", "that's wrong") or
  "what do you know about me" is a "task" needing "memory".
- "task": anything needing real/current data (the assistant HAS live web search: any weather, news,
  price, score, schedule or "search/look up ..." request is a task needing "web") or an action: the user's machine, files,
  clipboard, screen, apps, system status, the current time/date, anything online or recent
  (news, weather, prices, places, people), memory of past conversations, or doing something.
  Arithmetic, percentages, unit conversions, date math ("90 days from today", "days until X") and
  time-zone conversions are ALWAYS "task": the assistant must compute them with a tool, never from memory.

If the recent conversation shows a request that was cancelled or interrupted, ignore it: judge
the latest message entirely on its own.

Venting about a thing is NOT a request: the reply will be a short human reaction (an offer only when the
assistant can really help). Only a real ask ("check why the build failed", "fix my wifi") is a "task".
Small talk about the assistant's own mood, day or feelings is ALWAYS "reply": it is NOT a request
for system status, and "how are you / how's your day" never needs a tool.
If it is genuinely unclear whether real data or an action is needed, choose "task". Also list
which capabilities it probably needs, from: {", ".join(NEED_HINTS)}. For a "reply", "needs" is [].

Examples:
Message: Hey IRIS, how's your day going? Keep it to one sentence.
{{"kind": "reply", "needs": []}}
Message: thanks, that was helpful
{{"kind": "reply", "needs": []}}
Message: tell me a joke
{{"kind": "reply", "needs": []}}
Message: what's the difference between TCP and UDP?
{{"kind": "reply", "needs": []}}
Message: ugh, I've been at this bug for six hours and I'm fried
{{"kind": "reply", "needs": []}}
Message: this stupid build keeps failing
{{"kind": "reply", "needs": []}}
Message: my wifi has been garbage all morning
{{"kind": "reply", "needs": []}}
Message: ugh, this script crashes every single time
{{"kind": "reply", "needs": []}}
Message: why is the build failing? check the log
{{"kind": "task", "needs": ["shell", "files"]}}
Message: uh
{{"kind": "reply", "needs": []}}
Message: never mind
{{"kind": "reply", "needs": []}}
Recent conversation: assistant: Ten o'clock. / Latest message: no, it's at nine thirty
{{"kind": "reply", "needs": []}}
Message: what can you do?
{{"kind": "reply", "needs": []}}
Message: how much RAM am I using right now?
{{"kind": "task", "needs": ["system"]}}
Message: what's on my clipboard
{{"kind": "task", "needs": ["clipboard"]}}
Message: what's the weather like in Boston?
{{"kind": "task", "needs": ["web"]}}
Message: open notepad and type hello
{{"kind": "task", "needs": ["apps"]}}
Message: remember that my favorite color is teal
{{"kind": "task", "needs": ["memory"]}}
Message: what do you remember about my favorite color?
{{"kind": "task", "needs": ["memory"]}}
Message: what's 18% of 2,340
{{"kind": "task", "needs": ["math"]}}
Message: convert 72 F to C
{{"kind": "task", "needs": ["math"]}}
Message: what's 3pm Chicago time in Tokyo?
{{"kind": "task", "needs": ["math", "time"]}}

Reply with JSON only: {{"kind": "reply" | "task", "needs": [..]}}"""


# Deterministic guard for plain small talk (BUG-10: "how's your day going?" was
# once routed to system_info). Applies only to short messages that open like
# small talk AND mention no capability at all; everything else goes to the model.
_SMALL_TALK = re.compile(
    r"^\W*(?:(?:hey|hi|hello|yo|hiya|ok|okay)\W+)*(?:iris\W+)?(?:"
    r"hey|hi|hello|yo|hiya|good\s+(?:morning|afternoon|evening|night)|thanks|thank\s+you|"
    r"how(?:'s|\s+is|\s+are|\s+was)?\s+(?:you|your\s+(?:day|morning|evening|night)|it\s+going|things|everything)|"
    r"what'?s\s+up|who\s+are\s+you|nice\s+to\s+meet\s+you|tell\s+me\s+a\s+joke|you\s+(?:there|awake)"
    r")\b",
    re.IGNORECASE,
)
_CAPABILITY_WORDS = re.compile(
    r"\b(file|folder|clipboard|screen|cpu|ram|gpu|memory|disk|battery|open|run|execute|search|"
    r"weather|news|time|date|today|remind|timer|schedule|email|mail|calendar|window|app|python|"
    r"command|delete|price|download|install|screenshot|look|check|find|remember|notify|stats?|"
    r"status|usage|temperature)\b",
    re.IGNORECASE,
)


# A bare acknowledgement ("ok", "got it", "cool") asks for nothing: it gets a short word back, never a tool call
# (soak 2026-11-24: an "ok" after a delete card ran file_list/file_read for 11.6 s). Not when IRIS just asked a
# question: then "ok" is the answer to it and the model has to read it that way.
_BARE_ACK = re.compile(
    r"^\W*(?:(?:ok(?:ay)?|k|kk|alright|all\s+right|cool|got\s+it|fine|noted|understood|nice|great|perfect|"
    r"sounds\s+good|fair\s+enough|makes\s+sense|i\s+see|right)\b\W*)+(?:iris\W*)?$", re.I)


_BARE_THANKS = re.compile(
    r"^\W*(?:(?:ok(?:ay)?|cool|great|alright)\W+)?(?:thanks|thank\s+you|thx|ty|cheers)"
    r"(?:\W+(?:iris|a\s+lot|so\s+much|very\s+much|again|mate))*\W*$", re.I)


def is_bare_thanks(text: str) -> bool:
    """"thanks" and nothing else. The model, asked to reply to it after a denied delete, once said the files WERE
    deleted (live check 2026-11-25): a bare thank-you is answered from a short canned set, no history involved."""
    text = (text or "").strip()
    return 0 < len(text) <= 40 and bool(_BARE_THANKS.match(text))


def is_bare_ack(text: str, recent: list[dict] | None = None) -> bool:
    text = (text or "").strip()
    if not (0 < len(text) <= 40 and _BARE_ACK.match(text)):
        return False
    last = last_assistant_answer(recent)
    return not (last and last.rstrip().endswith("?"))


# Memory management ("forget that", "that's wrong, my sister is Maia", "remember that ...", "what do you
# know about me") needs the memory tools; a tool-free reply would just claim it did it.
_MEMORY_INTENT = re.compile(
    r"\bforget\s+(?:that|about|what|my|it|everything)\b|\bthat'?s\s+(?:wrong|incorrect|not\s+(?:right|true|correct))\b"
    r"|\b(?:please\s+)?remember\s+(?:that|my|this|i)\b|\bdon'?t\s+forget\b"
    r"|\bwhat\s+(?:do|did)\s+you\s+(?:know|remember)\s+about\s+me\b|\bwhat\s+(?:have\s+)?i\s+told\s+you\b"
    r"|\bwhat'?s\s+my\s+\w+(?:\s+\w+)?\s+(?:called|named)\b|\bcorrection\b",
    re.IGNORECASE,
)


def is_memory_intent(text: str) -> bool:
    return bool(_MEMORY_INTENT.search(text or ""))


def is_small_talk(text: str) -> bool:
    text = (text or "").strip()
    return 0 < len(text) <= 120 and bool(_SMALL_TALK.match(text)) and not _CAPABILITY_WORDS.search(text)


# FQ-16: "Reply with only the word READY." / "...what was the codeword again? Reply with only that word." are
# pure conversation. Sent to the agent they came back as "I need a specific request to act on".
_FORMAT_INSTRUCTION = re.compile(r"\b(?:reply|respond|answer|say)\b[^.?!]{0,40}\b(?:only|just|exactly)\b", re.IGNORECASE)


def is_format_instruction(text: str) -> bool:
    text = (text or "").strip()
    return 0 < len(text) <= 160 and bool(_FORMAT_INSTRUCTION.search(text)) and not _CAPABILITY_WORDS.search(text)


# "What did we just talk about?" is answered from the conversation itself. Sent to the agent it went looking for a
# tool and replied with the previous tool's result (live QA 2026-11-22). Whole short utterances only.
_RECAP = re.compile(
    r"^\W*(?:(?:ok|okay|so|and|hey|iris)\W+)*(?:"
    r"what\s+(?:were|was|did|have|are)\s+we\s+(?:just\s+|been\s+)?(?:talking|talked|discuss\w*|saying|said|say|cover\w*)"
    r"(?:\s+about)?|what\s+(?:did|was)\s+(?:i|we)\s+(?:just\s+)?(?:ask|asked|say|said|talk\w*)(?:\s+about)?|"
    r"what\s+was\s+(?:that|the\s+last\s+thing)\s+about|where\s+were\s+we|"
    r"(?:can|could)\s+you\s+(?:recap|sum\s+up|summari[sz]e)\s+(?:our|the|this)\s+(?:conversation|chat|talk|discussion)|"
    r"(?:recap|sum\s+up|summari[sz]e)\s+(?:our|the|this)\s+(?:conversation|chat|talk|discussion)|recap"
    r")(?:\s+(?:just\s+now|so\s+far|earlier|a\s+(?:minute|moment|second)\s+ago|again|here|today))*\W*$",
    re.IGNORECASE,
)


def is_recap_question(text: str) -> bool:
    text = (text or "").strip()
    return 0 < len(text) <= 100 and bool(_RECAP.match(text))


# Exact computations the offline calculators do (checksums, filter coefficients) are tasks, never small talk: the
# fast classifier sometimes called "CRC32 of the string iris" a conversation and the reply path has no tools.
_COMPUTE_TASK = re.compile(
    r"\bcrc\s*-?\d*\b|\bcrc\d|\bchecksums?\b|\b(?:hash|digest) of (?:the |this |a |my )?(?:string|text|word|bytes)\b|"
    r"\bbiquad\b|\bfilter coefficients?\b|\b(?:low|high|band)-?pass filter\b|\bfir filter\b|\bq\d+\.\d+\b", re.I)


def is_compute_task(text: str) -> bool:
    return bool(_COMPUTE_TASK.search(text or ""))


@dataclass
class Triage:
    kind: str                       # "reply" | "task"
    needs: list[str] = field(default_factory=list)
    fallback: bool = False          # True when the classifier failed and we defaulted


def last_assistant_answer(history: list[dict] | None) -> str | None:
    for m in reversed(history or []):
        if m.get("role") == "assistant" and m.get("content") and not str(m["content"]).startswith(("[", "Okay, stopped. I did not finish")):
            return str(m["content"])
    return None


def repair_check(text: str, history: list[dict] | None = None, session_id: str | None = None):
    """NF-15: deterministic repair-intent pre-check, run before ``classify`` (no model call).
    Returns ``{"repair": frame, "text": str}`` or None when ``text`` is not a repair.
    With ``session_id`` the R3-04 "why?" and R3-07 memory-receipt phrases are answered here too."""
    if session_id:
        out = repair.fast_path(text, session_id)
        if out is not None:
            return out
    last = last_assistant_answer(history)
    intent = repair.match(text, {"has_last_answer": last is not None})
    if intent and intent.action == "undo" and session_id:
        return None   # R16: a real session's "undo that" is answered by repair.run_undo_phrase (async, gated)
    return repair.respond(intent, last) if intent else None


_bg_corrections: set = set()


def _note_correction(text: str, recent: list[dict] | None, session_id: str | None) -> None:
    """P03d hook: let ``corrections`` see the user's message (fire and forget; it never raises into the turn)."""
    if not session_id:
        return
    try:
        import asyncio
        from hub.agent import corrections
        task = asyncio.ensure_future(corrections.observe(text, recent, session_id))
        _bg_corrections.add(task)
        task.add_done_callback(_bg_corrections.discard)
    except Exception:  # noqa: BLE001 - learning from corrections is a nicety
        log.debug("correction hook skipped", exc_info=True)


async def classify(text: str, recent: list[dict] | None = None, timeout: float = 20.0,
                   session_id: str | None = None) -> Triage:
    """Classify ``text``; ``recent`` is the last few {role, content} turns for context.
    ``session_id`` (optional) lets the correction-capture hook watch the message (P03d)."""
    _note_correction(text, recent, session_id)
    if is_bare_thanks(text):
        return Triage("reply", ["ack", "thanks"])
    if is_small_talk(text) or is_format_instruction(text):
        return Triage("reply")
    if is_bare_ack(text, recent):
        return Triage("reply", ["ack"])
    if is_compute_task(text):
        return Triage("task", ["math"])
    if is_recap_question(text):
        return Triage("reply", ["recap"])
    from hub.agent import roam_guard
    if roam_guard.is_own_camera_request(text):
        return Triage("reply", ["cameras"])      # no tool reaches the owner's own cameras: say so, never go looking
    if roam_guard.is_referentless_edit(text):
        return Triage("reply", ["clarify"])      # "make it better": resolve "it" from the conversation or ask, no tools
    if is_memory_intent(text):
        return Triage("task", ["memory"])
    # Current-info requests (weather/news/prices/scores/"search the web") and arguments that IRIS
    # HAS web access are never plain conversation: a reply has no tools and invents "no internet".
    if webneed.needs_web(text) or webneed.refusal_followup(text, recent) or webneed.mentions_page(text):
        return Triage("task", ["web"])
    # Stable knowledge / coding questions and follow-ups to a just-answered knowledge question have
    # nothing to look up or run: answer directly (BUG-32/33), unless they ask for current info.
    if webneed.is_knowledge_question(text) or webneed.knowledge_followup(text, recent):
        return Triage("reply")
    context = ""
    if recent:
        tail = recent[-4:]
        context = "Recent conversation:\n" + "\n".join(
            f"{m.get('role')}: {str(m.get('content', ''))[:200]}" for m in tail) + "\n\n"
    prompt = f"{context}Latest message: {text}"
    try:
        data = await models.chat_json("fast", prompt, system=_SYSTEM, timeout=timeout)
    except (RuntimeError, ValueError) as e:
        log.warning("triage failed, defaulting to task: %s", e)
        return Triage("task", fallback=True)
    if not isinstance(data, dict):
        return Triage("task", fallback=True)
    kind = str(data.get("kind", "")).strip().lower()
    if kind not in ("reply", "task"):
        return Triage("task", fallback=True)
    raw_needs = data.get("needs") or []
    needs = [str(n).strip().lower() for n in raw_needs if isinstance(n, str)] \
        if isinstance(raw_needs, list) else []
    needs = [n for n in needs if n in NEED_HINTS]
    # A "reply" that names a capability is self-contradictory; trust the capability.
    if kind == "reply" and needs:
        kind = "task"
    return Triage(kind, needs)
