"""Spoken-form normalization for FINAL agent answers headed to the display and to TTS.

Tool results tend to leak into the answer as data ("CPU at 23.4%, 16 cores, 47 °C",
markdown bullets, 10:00-10:15, file listings). A voice should say them the way a person
would. Two layers, deterministic first:

1. ``normalize`` - strip markdown/tables/bullets/emoji/JSON-ish text, turn symbols and units
   into words, say clock times and ranges the way people do, round long decimals, cap list
   items ("and three more").
2. ``speakable`` - ``normalize``, then, only if the answer is still long / numeric-heavy / list
   shaped, an optional fast-role rewrite ("say it like a person would out loud"). The rewrite is
   VALIDATED (every number and name must come from the original, failures must stay failures,
   it must be short and plain) and bounded by a strict timeout; any problem keeps the
   deterministic version. The agent prompts are deliberately untouched: heavier speech prompts
   made qwen2.5:7b stop calling tools.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re

log = logging.getLogger("iris.speech")

MAX_LIST_ITEMS = 3
REWRITE_TIMEOUT_S = 8.0
LONG_WORDS = 35
MANY_NUMBERS = 4

_ONES = ("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
         "fifteen sixteen seventeen eighteen nineteen").split()
_TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()


def num_words(n: int) -> str:
    """0-999 in words (enough for hours, minutes and small list counts)."""
    if n < 0:
        return "minus " + num_words(-n)
    if n < 20:
        return _ONES[n]
    if n < 100:
        return _TENS[n // 10] + ("" if n % 10 == 0 else " " + _ONES[n % 10])
    if n < 1000:
        return _ONES[n // 100] + " hundred" + ("" if n % 100 == 0 else " " + num_words(n % 100))
    return str(n)


# --------------------------------------------------------------------------- markdown / structure

_EMOJI = re.compile("[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F000-\U0001F2FF⭐✅❌]")
_BULLET = re.compile(r"^\s*(?:[-*•●▪]|\d{1,2}[.)])\s+(.*\S)\s*$")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")
_FENCE = re.compile(r"```[a-zA-Z0-9]*\n?(.*?)```", re.S)


def _strip_inline_markdown(s: str) -> str:
    s = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", s)          # links / images -> text
    s = re.sub(r"(\*\*|__)(.+?)\1", r"\2", s)                  # bold
    s = re.sub(r"(?<![\w*])\*(?!\s)([^*\n]+?)\*(?![\w*])", r"\1", s)   # italics
    s = re.sub(r"`([^`]*)`", r"\1", s)
    s = re.sub(r"^\s*#{1,6}\s*", "", s)
    s = re.sub(r"^\s*>\s?", "", s)
    return s


def _jsonish(s: str) -> str:
    """Render a JSON object/array embedded in text as plain "key value" speech."""
    def render(v) -> str:
        if isinstance(v, dict):
            return ", ".join(f"{str(k).replace('_', ' ')} {render(x)}" for k, x in v.items()
                             if x not in (None, "") and k not in ("ok", "returncode"))
        if isinstance(v, list):
            items = [render(x) for x in v]
            return _cap(items)
        if isinstance(v, bool):
            return "yes" if v else "no"
        return str(v)

    def repl(m: re.Match) -> str:
        chunk = m.group(0)
        try:
            return render(json.loads(chunk))
        except (ValueError, TypeError):
            return re.sub(r'[{}\[\]"]', "", chunk)
    return re.sub(r"\{[^{}]*\}|\[[^\[\]]*:[^\[\]]*\]", repl, s)


def _cap(items: list[str], limit: int = MAX_LIST_ITEMS) -> str:
    items = [i.strip().rstrip(".;,") for i in items if i and i.strip()]
    if len(items) <= limit:
        if len(items) > 1:
            return ", ".join(items[:-1]) + " and " + items[-1]
        return items[0] if items else ""
    more = len(items) - limit
    return ", ".join(items[:limit]) + f", and {num_words(more)} more"


def _restructure(text: str) -> str:
    """Flatten bullets, numbered lists, tables and bare one-per-line listings into prose."""
    text = _FENCE.sub(lambda m: m.group(1), text)
    lines = text.splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if _TABLE_ROW.match(line) or _TABLE_SEP.match(line):
            rows = []
            while i < len(lines) and (_TABLE_ROW.match(lines[i]) or _TABLE_SEP.match(lines[i])):
                if not _TABLE_SEP.match(lines[i]):
                    cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                    rows.append(" ".join(c for c in cells if c))
                i += 1
            if len(rows) > 1:
                rows = rows[1:]            # first row is the header
            out.append(_cap(rows) + ".")
            continue
        if _BULLET.match(line):
            items = []
            while i < len(lines) and _BULLET.match(lines[i]):
                items.append(_strip_inline_markdown(_BULLET.match(lines[i]).group(1)))
                i += 1
            out.append(_cap(items) + ".")
            continue
        # a run of 5+ short unpunctuated lines is a raw listing (file names, process names)
        j = i
        while j < len(lines) and lines[j].strip() and len(lines[j].split()) <= 6 \
                and not re.search(r"[.!?:]\s*$", lines[j]):
            j += 1
        if j - i >= 5:
            out.append(_cap([_strip_inline_markdown(x) for x in lines[i:j]]) + ".")
            i = j
            continue
        out.append(_strip_inline_markdown(line))
        i += 1
    return "\n".join(out)


# --------------------------------------------------------------------------- numbers, units, times

_UNITS = (
    (r"\s*°\s*C\b", " degrees"), (r"\s*°\s*F\b", " degrees fahrenheit"), (r"\s*°", " degrees"),
    (r"\s*%", " percent"),
    (r"(?<=\d)\s*TB\b", " terabytes"), (r"(?<=\d)\s*GB\b", " gigabytes"),
    (r"(?<=\d)\s*MB\b", " megabytes"), (r"(?<=\d)\s*KB\b", " kilobytes"),
    (r"(?<=\d)\s*GiB\b", " gigabytes"), (r"(?<=\d)\s*MiB\b", " megabytes"),
    (r"(?<=\d)\s*GHz\b", " gigahertz"), (r"(?<=\d)\s*MHz\b", " megahertz"),
    (r"(?<=\d)\s*ms\b", " milliseconds"), (r"(?<=\d)\s*fps\b", " frames per second"),
    (r"(?<=\d)\s*W\b", " watts"),
)
_SYMBOLS = (("&", " and "), ("→", " to "), ("->", " to "), ("≈", " about "), ("~", "about "),
            ("–", "-"), ("—", " - "), ("‘", "'"), ("’", "'"),
            ("“", '"'), ("”", '"'), ("…", "..."), (" ", " "))

_TIME = r"(\d{1,2}):(\d{2})(?::\d{2})?\s*([ap]\.?m\.?)?"
_TIME_RANGE = re.compile(rf"\b{_TIME}\s*[-–to]{{1,3}}\s*{_TIME}(?!\d)", re.I)
_TIME_ONE = re.compile(rf"\b{_TIME}(?!\d)", re.I)


def _say_time(h: int, m: int, suffix: str | None, *, bare_hour_ok: bool = True) -> str:
    suffix = (suffix or "").lower().replace(".", "")
    if suffix == "pm" and h < 12:
        h += 12
    if suffix == "am" and h == 12:
        h = 0
    hour12 = h % 12 or 12
    tail = {"am": " a m", "pm": " p m"}.get(suffix, "")
    if m == 0:
        return num_words(hour12) + (tail if tail else (" o'clock" if not bare_hour_ok else ""))
    mins = ("oh " + num_words(m)) if m < 10 else num_words(m)
    return f"{num_words(hour12)} {mins}{tail}"


def _times(s: str) -> str:
    def rng(m: re.Match) -> str:
        h1, m1, s1, h2, m2, s2 = (m.group(i) for i in range(1, 7))
        if int(h1) > 24 or int(h2) > 24 or int(m1) > 59 or int(m2) > 59:
            return m.group(0)
        return (f"{_say_time(int(h1), int(m1), s1 or s2)} to "
                f"{_say_time(int(h2), int(m2), s2, bare_hour_ok=False)}")

    def one(m: re.Match) -> str:
        h, mi, suf = int(m.group(1)), int(m.group(2)), m.group(3)
        if h > 24 or mi > 59:
            return m.group(0)
        return _say_time(h, mi, suf, bare_hour_ok=False)
    return _TIME_ONE.sub(one, _TIME_RANGE.sub(rng, s))


def _round_decimals(s: str) -> str:
    def repl(m: re.Match) -> str:
        whole, frac = m.group(1), m.group(2)
        if len(frac) <= 1:
            return m.group(0)
        v = float(f"{whole}.{frac}")
        if abs(v) >= 100:
            return str(round(v))
        r = round(v, 1)
        return str(int(r)) if r == int(r) else str(r)
    return re.sub(r"(?<![\w.])(\d+)\.(\d{2,})\b(?!\.\d)", repl, s)


_EXT = r"txt|zip|pdf|py|json|md|csv|exe|png|jpe?g|docx?|xlsx?|log|ini|mp[34]|wav|bat|ps1|js|ts"


def _names_and_paths(s: str) -> str:
    # absolute paths -> last component
    s = re.sub(r"(?:[A-Za-z]:)?(?:[\\/][^\\/\s'\"]+){2,}", lambda m: re.split(r"[\\/]", m.group(0))[-1], s)
    s = re.sub(rf"\b([\w-]+)\.({_EXT})\b", r"\1 \2", s, flags=re.I)
    for _ in range(3):
        s = re.sub(r"\b([A-Za-z0-9]+)_([A-Za-z0-9]+)\b", r"\1 \2", s)
    return s


def normalize(text: str, *, verbatim: bool = False) -> str:
    """Deterministic spoken-form cleanup. ``verbatim`` (read-back of clipboard/file text) only
    strips markdown and emoji and leaves the content itself alone."""
    s = (text or "").replace("\r\n", "\n")
    # gpt-oss likes narrow no-break spaces and non-breaking hyphens; TTS and ASCII-only
    # displays choke on them (and they defeat every regex below).
    s = re.sub(r"[         ​]", " ", s)
    s = re.sub(r"[‐‑‒]", "-", s)
    s = _EMOJI.sub("", s)
    s = _restructure(s)
    if verbatim:
        return re.sub(r"[ \t]+", " ", s).strip()
    s = _jsonish(s)
    for a, b in _SYMBOLS:
        s = s.replace(a, b)
    s = _times(s)
    s = _round_decimals(s)
    for pat, rep in _UNITS:
        s = re.sub(pat, rep, s)
    s = _names_and_paths(s)
    s = re.sub(r"\s*(?:/s)\b", " per second", s)
    s = re.sub(r"[ \t]*\n[ \t]*", " ", s)
    s = re.sub(r"\s{2,}", " ", s)
    s = re.sub(r"\s+([,.;:!?])", r"\1", s)
    s = re.sub(r"([.!?])\s*\.", r"\1", s)
    return s.strip()


# --------------------------------------------------------------------------- voice-only scrub (human-voice V-05)
#
# What is SHOWN keeps the exact link / path / setting name he may need to copy; what is SPOKEN says "on screen"
# instead of reading it out. Run by ``brain._speak_response`` just before synthesis, never on read-backs.

_V_FENCE = re.compile(r"```[a-zA-Z0-9]*\n?.*?```", re.S)
_V_CODE = re.compile(r"`[^`\n]{1,200}`")
_V_URL = re.compile(r"\b(?:https?://|www\.)[^\s<>\"']+", re.I)
_V_WINPATH = re.compile(r"(?<![\w])(?:[A-Za-z]:[\x5c/]|\x5c\x5c)[^\s<>\"'|*?]*")   # \x5c is a backslash
_V_POSIX = re.compile(r"(?<![\w/.])(?:~|\.{1,2})?/(?:[\w.@+-]+/)+[\w.@+-]*|(?<![\w/.])\b[\w-]+(?:/[\w.-]+)+\.\w{1,5}\b|(?<![\w/.])\b[\w-]+/\.\w+\b")
_V_SETTING = re.compile(r"(?:\b[Tt]he\s+)?\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b")
_V_TRAIL = ".,;:!?)]}\"'"


def for_voice(text: str) -> str:
    """Spoken version of a finished answer: links, paths, code and ALL_CAPS settings become "the link / path / command /
    setting on screen". "on screen" is said at most once; a repeat of the same kind is shortened to "the link".
    Plain text is returned unchanged."""
    if not text:
        return text
    said_screen = [False]
    seen: set[str] = set()

    def sub(kind: str, noun: str):
        def _r(m: "re.Match[str]") -> str:
            tail = ""
            tok = m.group(0)
            while tok and tok[-1] in _V_TRAIL and kind in ("link", "path"):
                tail = tok[-1] + tail
                tok = tok[:-1]
            if kind in seen or said_screen[0]:
                return f"the {noun}{tail}"
            seen.add(kind)
            said_screen[0] = True
            return f"the {noun} on screen{tail}"
        return _r

    out = _V_FENCE.sub(sub("command", "command"), text)
    out = _V_CODE.sub(sub("command", "command"), out)
    out = _V_URL.sub(sub("link", "link"), out)
    out = _V_WINPATH.sub(sub("path", "path"), out)
    out = _V_POSIX.sub(sub("path", "path"), out)
    out = _V_SETTING.sub(sub("setting", "setting"), out)
    return out


# --------------------------------------------------------------------------- when to rewrite

_NUM = re.compile(r"\d+(?:\.\d+)?")


def needs_rewrite(original: str, cleaned: str | None = None) -> bool:
    """Long, numeric-heavy or list-shaped answers read badly aloud even after cleanup."""
    cleaned = cleaned if cleaned is not None else normalize(original)
    words = len(cleaned.split())
    if words > LONG_WORDS:
        return True
    if len(_NUM.findall(original)) > MANY_NUMBERS:
        return True
    return bool(re.search(r"^\s*(?:[-*•]|\d+[.)])\s+\S", original, re.M)
                or len(re.findall(r"^\s*\|", original, re.M)) >= 2)


# --------------------------------------------------------------------------- rewrite validation

_NEG = re.compile(r"\b(not|no|n't|cannot|failed|fail|failure|error|couldn't|can't|unable|"
                  r"didn't|wasn't|declined|denied|refused|missing|nothing)\b|n't\b", re.I)
_WORD_NUM = {w: i for i, w in enumerate(_ONES)}
_WORD_NUM.update({t: 10 * i for i, t in enumerate(_TENS) if t != "_"})
_WORD_NUM.update({"hundred": 100, "thousand": 1000})
_SMALL = set(_WORD_NUM) | {"point"}
_COMMON_CAPS = frozenset("""i i'm i've i'll i'd the a an and but so it its that this there here you your yes no
ok okay sure well now then also just about boss iris monday tuesday wednesday thursday friday saturday
sunday today tomorrow tonight yesterday""".split())


def numbers_in(text: str) -> list[float]:
    """Numeric values in ``text``, digit or spelled out ("twenty three point four")."""
    vals = [float(x.replace(",", "")) for x in re.findall(r"\d[\d,]*(?:\.\d+)?", text)]
    toks = re.findall(r"[a-z']+|\d+", text.lower().replace("-", " "))
    i = 0
    while i < len(toks):
        if toks[i] in _WORD_NUM:
            total, cur, j = 0, 0, i
            while j < len(toks) and toks[j] in _WORD_NUM:
                w = _WORD_NUM[toks[j]]
                if w == 100:
                    cur = max(cur, 1) * 100
                elif w == 1000:
                    total, cur = total + max(cur, 1) * 1000, 0
                else:
                    cur += w
                j += 1
            val = float(total + cur)
            if j + 1 < len(toks) and toks[j] == "point" and toks[j + 1] in _WORD_NUM:
                val += _WORD_NUM[toks[j + 1]] / 10
                j += 2
            vals.append(val)
            i = j
        else:
            i += 1
    return vals


def _names_in(text: str) -> set[str]:
    """Capitalised words that are not sentence starts or common words (likely proper names)."""
    out = set()
    for sent in re.split(r"(?<=[.!?])\s+", text):
        words = re.findall(r"[A-Za-z][\w'-]*", sent)
        for w in words[1:]:
            if w[0].isupper() and w.lower() not in _COMMON_CAPS:
                out.add(w.lower())
    return out


def validate_rewrite(original: str, rewrite: str) -> bool:
    """True only when ``rewrite`` adds no fact the original did not contain."""
    if not rewrite or not rewrite.strip():
        return False
    if len(rewrite.split()) > 60 or len(rewrite.split()) < 2:
        return False
    if re.search(r"[*_`#|{}\[\]<>]|https?://|\n\s*(?:[-*•]|\d+[.)])\s", rewrite):
        return False
    if len(numbers_in(original)) > MANY_NUMBERS and len(numbers_in(rewrite)) > 3:
        return False   # parroting the data back is not a rewrite
    if len(rewrite.split()) > max(12, int(0.8 * len(normalize(original).split()))):
        return False
    pool = numbers_in(original) + numbers_in(normalize(original))
    for v in numbers_in(rewrite):
        # a rounded figure ("about twenty four" for 23.6) is fine; an invented one is not
        if not any(abs(v - p) <= max(1.0, abs(p) * 0.06) for p in pool):
            return False
    orig_l = original.lower() + " " + normalize(original).lower()
    for name in _names_in(rewrite):
        if name not in orig_l:
            return False
    if _NEG.search(original) and not _NEG.search(rewrite):
        return False   # a failure must not turn into a success
    return True


_REWRITE_SYSTEM = (
    "You turn a written assistant answer into what a calm, capable person would SAY out loud, "
    "in ONE or TWO short sentences (under 30 words). Do not read the data out: give the gist and "
    "mention at most three figures, the ones that matter, rounded the way people talk (about "
    "nineteen gigs, around sixty percent). Keep every fact true: use only numbers, names and "
    "results that appear in the text, never add anything, never turn a failure into a success. "
    "No lists, no symbols, no markdown, no greeting or sign-off. Reply with only the spoken text."
    "\n\n"
    "Example input: CPU at 23.4 percent, 16 cores. RAM 61 percent used, about 19.6 gigabytes of "
    "31.9 gigabytes. Disk 72 percent full, 263 gigabytes free. GPU at 8 percent, 47 degrees."
    "\n"
    "Example output: Everything's calm. CPU is around a quarter busy and RAM is at about sixty percent."
    "\n\n"
    "Example input: Standup ten to ten fifteen, Design review one thirty, Lunch twelve p m, Dentist "
    "three forty five, and two more."
    "\n"
    "Example output: You've got standup first thing, a design review at one thirty, and a few more after that."
)


def _rewrite_enabled() -> bool:
    return os.environ.get("IRIS_SPEECH_REWRITE", "1").strip().lower() not in ("0", "false", "off", "no")


async def _llm_rewrite(cleaned: str) -> str:
    from hub import models
    res = await models.chat(
        "fast", [{"role": "system", "content": _REWRITE_SYSTEM},
                 {"role": "user", "content": cleaned}],
        think=False, options={"temperature": 0.2, "num_predict": 120}, timeout=REWRITE_TIMEOUT_S)
    return res.content.strip().strip('"')


def speech_budget(text: str, budget: int | None) -> str:
    """Cap ``text`` at ``budget`` words (R3-13), keeping whole sentences when any fit."""
    if not text or not budget or budget <= 0 or len(text.split()) <= budget:
        return text
    sentences = re.findall(r"[^.!?]+[.!?]+|[^.!?]+$", text.strip())
    out: list[str] = []
    used = 0
    for sent in sentences:
        n = len(sent.split())
        if used + n > budget:
            break
        out.append(sent.strip())
        used += n
    if out:
        return " ".join(out)
    return " ".join(text.split()[:budget]).rstrip(",;:") + "."


_budget = speech_budget


async def speakable(text: str, *, verbatim: bool = False, rewrite: bool = True,
                    speech_budget: int | None = None) -> str:
    """The final text shown and spoken for an agent answer. Never raises; never empty if ``text`` isn't.

    ``speech_budget`` (words, R3-13) trims the result to whole sentences; ignored when verbatim."""
    out = await _speakable(text, verbatim=verbatim, rewrite=rewrite)
    return out if verbatim else _budget(out, speech_budget)


async def _speakable(text: str, *, verbatim: bool = False, rewrite: bool = True) -> str:
    try:
        cleaned = normalize(text, verbatim=verbatim)
    except Exception:  # noqa: BLE001 - a cleaner bug must not eat the answer
        log.exception("speech normalize failed")
        return (text or "").strip()
    if not cleaned:
        return (text or "").strip()
    if verbatim or not rewrite or not _rewrite_enabled() or not needs_rewrite(text, cleaned):
        return cleaned
    try:
        candidate = normalize(await asyncio.wait_for(_llm_rewrite(cleaned),
                                                     timeout=REWRITE_TIMEOUT_S + 1))
    except (asyncio.TimeoutError, RuntimeError, ValueError) as e:
        log.info("speech rewrite skipped: %s", e)
        return cleaned
    if validate_rewrite(text, candidate):
        return candidate
    log.info("speech rewrite rejected by validation; keeping deterministic text")
    return cleaned
