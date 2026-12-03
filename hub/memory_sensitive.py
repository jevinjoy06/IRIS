"""Sensitive-content classifier for what IRIS may remember (P03a).

``classify(text) -> set[str]`` returns category names. Pure and deterministic
except the optional layer 3, which is injected by the caller (so this module
imports nothing from the hub and never touches a model or the network).

Layers:
  1. Regex/checksum: ID numbers (SSN, Luhn card, IBAN mod-97, passport, bank
     account/routing), credentials (password/PIN/api key + a value), and
     third-party contact data (a phone number or street address next to a
     third-party cue such as "my mom's" or "Dana's").
  2. Lexicon (``hub/sensitive_lexicon.json``): health, religion, politics,
     sexuality, immigration. "strong" terms flag on their own. "weak" terms
     (a first name, a course, a brand) never flag alone.
  3. Optional ``ambiguous_check(text, categories) -> set[str]``: asked only when
     a weak hit survived the academic-context guard. The caller wires it to the
     fast model ONLY when the residency router says it is already loaded; the
     default is None, so an ambiguous text is not flagged.

Categories: id_number, credential, third_party_contact, third_party_location,
health, religion, politics, sexuality, immigration.

``credential`` is special: it is never stored, explicit or not
(see ``is_never_store``). Nothing here logs text.
"""
from __future__ import annotations

import json
import logging
import re
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import Callable, Iterable

log = logging.getLogger("iris.memory_sensitive")

CATEGORIES = (
    "id_number", "credential", "third_party_contact", "third_party_location",
    "health", "religion", "politics", "sexuality", "immigration",
)
LEXICON_CATEGORIES = ("health", "religion", "politics", "sexuality", "immigration")
NEVER_STORE = frozenset({"credential"})

LEXICON_PATH = Path(__file__).resolve().parent / "sensitive_lexicon.json"   # ships with the hub (scripts/package_hub.py)

AmbiguousCheck = Callable[[str, "frozenset[str]"], Iterable[str]]

# ---------------------------------------------------------------- layer 1

_SSN = re.compile(r"(?<![\d-])(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}(?![\d-])")
_CARD_CAND = re.compile(r"(?<!\d)\d(?:[ -]?\d){12,18}(?!\d)")
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,4})?\b")
_PASSPORT = re.compile(r"\bpassport\b[^.\n]{0,25}?(?:number|no\.?|#|is|:)?\s*[:#]?\s*((?=[A-Z0-9]*\d)[A-Z0-9]{6,9})\b", re.I)
_BANK_ACCT = re.compile(
    r"\b(?:account|acct|routing)\s*(?:number|no\.?|#)?\s*(?:is|:|=|#)?\s*(\d[\d -]{5,20}\d)\b", re.I)
_CRED = re.compile(
    r"\b(?:pass(?:word|code|wd|phrase)|pwd|pin(?: code| number)?|api[ _-]?key|secret(?: key)?|access token|auth token|"
    r"bearer token|private key|recovery (?:code|phrase)|seed phrase|2fa code|otp)\b"
    r"[^.\n]{0,30}?(?:\bis\b|\bare\b|:|=|->)\s*[\"'`]?(\S{3,})", re.I)
_CRED_TOKEN = re.compile(r"\b(?:sk|pk|ghp|gho|xox[bp]|AKIA)[-_A-Za-z0-9]{12,}")
_PHONE = re.compile(r"(?<![\d-])(?:\+?\d{1,2}[ .-])?\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4}(?![\d-])")
_ADDRESS = re.compile(
    r"\b\d{1,5}\s+(?:[A-Z][\w.]*\s+){1,3}(?:st|street|ave|avenue|rd|road|blvd|boulevard|ln|lane|dr|drive|ct|court|way|pl|place|terrace|trail)\b\.?",
    re.I)
_THIRD_PARTY = re.compile(
    r"\b(?:mom|mum|mother|dad|father|wife|husband|partner|girlfriend|boyfriend|sister|brother|son|daughter|"
    r"friend|neighbou?r|boss|coworker|colleague|ex|aunt|uncle|grandma|grandpa|grandmother|grandfather|cousin|landlord|"
    r"roommate|teacher|doctor)(?:'s|s')?\b|\b[A-Z][a-z]{2,}'s\b", re.I)
_LOCATION_VERB = re.compile(r"\b(?:lives?|living|stays?|staying|moved|located|address)\b", re.I)


def _luhn(digits: str) -> bool:
    total, flip = 0, False
    for ch in reversed(digits):
        d = ord(ch) - 48
        if flip:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        flip = not flip
    return total % 10 == 0


def _iban_ok(raw: str) -> bool:
    s = raw.replace(" ", "").upper()
    if not 15 <= len(s) <= 34:
        return False
    s = s[4:] + s[:4]
    try:
        return int("".join(str(int(c, 36)) for c in s)) % 97 == 1
    except ValueError:
        return False


def _layer1(text: str) -> set[str]:
    out: set[str] = set()
    if _SSN.search(text):
        out.add("id_number")
    for m in _CARD_CAND.finditer(text):
        digits = re.sub(r"\D", "", m.group(0))
        if 13 <= len(digits) <= 19 and _luhn(digits) and len(set(digits)) > 1:
            out.add("id_number")
    for m in _IBAN.finditer(text):
        if _iban_ok(m.group(0)):
            out.add("id_number")
    m = _PASSPORT.search(text)
    if m:
        out.add("id_number")
    m = _BANK_ACCT.search(text)
    if m and len(re.sub(r"\D", "", m.group(1))) >= 6:
        out.add("id_number")
    if _CRED.search(text) or _CRED_TOKEN.search(text):
        out.add("credential")
    if _THIRD_PARTY.search(text):
        if _PHONE.search(text):
            out.add("third_party_contact")
        if _ADDRESS.search(text) and _LOCATION_VERB.search(text):
            out.add("third_party_location")
    return out


# ---------------------------------------------------------------- layer 2

@lru_cache(maxsize=4)
def _load_lexicon(path: str) -> dict:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        # Fail loud once, keep layer 1 working. Never raise into the write path.
        log.error("sensitive lexicon unavailable (%s): layer 2 disabled", type(e).__name__)
        return {}

    def term_re(terms: list[str]) -> re.Pattern | None:
        if not terms:
            return None
        alts = "|".join(re.escape(t) for t in sorted(terms, key=len, reverse=True))
        return re.compile(rf"(?<![\w-])(?:{alts})(?![\w])", re.I)

    compiled: dict = {"cues": term_re(raw.get("academic_cues", [])), "cats": {}}
    for cat in LEXICON_CATEGORIES:
        spec = raw.get(cat) or {}
        pats = [re.compile(p, re.I) for p in spec.get("patterns", [])]
        compiled["cats"][cat] = (term_re(spec.get("strong", [])), term_re(spec.get("weak", [])), pats)
    return compiled


def _layer2(text: str, lex: dict) -> tuple[set[str], set[str]]:
    """Return (strong categories, categories with only weak hits that survive the context guard)."""
    strong: set[str] = set()
    weak: set[str] = set()
    if not lex:
        return strong, weak
    cue = lex["cues"]
    has_cue = bool(cue and cue.search(text))
    for cat, (s_re, w_re, pats) in lex["cats"].items():
        if (s_re and s_re.search(text)) or any(p.search(text) for p in pats):
            strong.add(cat)
        elif w_re and w_re.search(text) and not has_cue:
            weak.add(cat)
    return strong, weak



# ---------------------------------------------------------------- normalisation (W2A security review)
# Zero-width / format characters, fullwidth forms, combining marks, Cyrillic/Greek lookalikes, spaced-out letters and
# leetspeak must not hide a credential or a sensitive term. Every variant is classified and the results are unioned, so
# the original text can only ever add categories (over-flagging is the fail-closed direction).
_CONFUSABLES = str.maketrans({
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "х": "x", "у": "y",
    "і": "i", "ѕ": "s", "ј": "j", "һ": "h", "ԁ": "d", "ѵ": "v", "к": "k",
    "т": "t", "м": "m", "н": "h", "в": "b",
    "ο": "o", "α": "a", "ρ": "p", "ν": "v", "ι": "i", "τ": "t", "κ": "k",
    "ε": "e", "υ": "u", "ı": "i",
})
_SPACED = re.compile(r"(?<![A-Za-z])(?:[A-Za-z][ .\-_]){2,}[A-Za-z](?![A-Za-z])")
_LEET_TOKEN = re.compile(r"[A-Za-z0-9@$]{4,24}")
_LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s"})


def _leet(tok: re.Match) -> str:
    t = tok.group(0)
    return t.translate(_LEET) if re.search(r"[A-Za-z]", t) and re.search(r"[0-9@$]", t) else t


def _variants(text: str) -> list[str]:
    nfkd = unicodedata.normalize("NFKD", text)
    clean = "".join(ch for ch in nfkd if unicodedata.category(ch) not in ("Cf", "Mn", "Me")
                    and (ch.isspace() or unicodedata.category(ch) != "Cc"))
    folded = clean.translate(_CONFUSABLES)
    collapsed = _SPACED.sub(lambda m: re.sub(r"[ .\-_]", "", m.group(0)), folded)
    leet = _LEET_TOKEN.sub(_leet, collapsed)
    out: list[str] = []
    for v in (text, folded, collapsed, leet):
        if v not in out:
            out.append(v)
    return out

# ---------------------------------------------------------------- public API

def classify(text: str, *, ambiguous_check: AmbiguousCheck | None = None,
             lexicon_path: str | Path | None = None) -> set[str]:
    """Categories of sensitive content in ``text`` (empty set = nothing found)."""
    if not text or not isinstance(text, str):
        return set()
    text = text[:4000]  # bounded work; facts are capped well below this
    lex = _load_lexicon(str(lexicon_path or LEXICON_PATH))
    found: set[str] = set()
    strong: set[str] = set()
    weak: set[str] = set()
    for variant in _variants(text):
        found |= _layer1(variant)
        st, wk = _layer2(variant, lex)
        strong |= st
        weak |= wk
    found |= strong
    weak -= found
    if weak and ambiguous_check is not None:
        try:
            verdict = {c for c in ambiguous_check(text, frozenset(weak)) if c in weak}
        except Exception as e:  # noqa: BLE001 - a flaky model must not break writes
            log.warning("ambiguous_check failed (%s); treating as not sensitive", type(e).__name__)
            verdict = set()
        found |= verdict
    return found


def is_never_store(categories: Iterable[str]) -> bool:
    """True when the text must not be stored at all (credentials)."""
    return bool(NEVER_STORE.intersection(categories))


def to_column(categories: Iterable[str]) -> str:
    """Stable comma list for the ``facts.sensitive`` column."""
    return ",".join(sorted(set(categories)))


def from_column(value: str | None) -> set[str]:
    return {c for c in (value or "").split(",") if c}
