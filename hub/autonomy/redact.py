"""Fail-closed redaction for the eval corpus (SA-AUT3 F1).

``redact_result(text)`` is an allow-by-exception pipeline:

  1. fold: NFKC, lookalike letters (Cyrillic / Greek) to ASCII, zero-width and other format characters removed, runs of
     single spaced characters ("j o h n", "5 5 5") joined, so obfuscation cannot split a token;
  2. mask: every detector in ``DETECTORS`` (e-mail incl. "name [at] host dot com", URLs, paths, key shapes, credentials,
     dates of birth, national ids, IBAN/BIC, MAC/IP, Luhn cards, phone numbers in any grouping, spelled-out digits,
     street addresses in several languages, PO boxes, postcodes) and then a conservative capitalised-name heuristic that
     does not depend on any stored facts;
  3. FINAL SAFETY SCAN of the masked text with an independent residue scanner. Any digit run of 6+, '@', a password-family
     word, a key-shaped token, a URL scheme, an IP or spelled-out digits left over means the WHOLE sample is DROPPED;
  4. low confidence (more than ``LOW_CONFIDENCE_RATIO`` of the words were masked) also drops the text. The caller then
     falls back to structural fields only (lengths, flags): see ``selfeval._item``.

Over-masking is the design: a sample that loses a few harmless words is fine, one that keeps a card number is not.
Pure functions, stdlib only, no network, bounded input size (``MAX_INPUT``).
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Callable, Iterable, Pattern

MAX_INPUT = 6000
LOW_CONFIDENCE_RATIO = 0.5

_DIGIT_WORDS = "zero|oh|one|two|three|four|five|six|seven|eight|nine|ten"


def _confusables() -> dict:
    try:
        from hub.autonomy import domains
        return dict(domains.CONFUSABLES)
    except Exception:  # noqa: BLE001 - the table is an extra layer; folding still works without it
        return {}


_CONF = _confusables()
_SPACED_RUN = re.compile(r"(?<![^\W_])(?:[^\W_]\s){2,}[^\W_](?![^\W_])")
_DOTTED_LETTERS = re.compile(r"(?<![^\W\d_])(?:[^\W\d_][.\-_·•*]){3,}[^\W\d_](?![^\W\d_])")


def fold(text: str) -> str:
    """NFKC, lookalikes to ASCII, format characters (zero width etc.) dropped, spaced single characters joined."""
    t = unicodedata.normalize("NFKC", str(text or "")[:MAX_INPUT]).translate(_CONF)
    t = "".join(c for c in t if unicodedata.category(c) not in ("Cf", "Cc") or c in "\n\t ")
    t = _SPACED_RUN.sub(lambda m: re.sub(r"\s", "", m.group(0)), t)
    t = _DOTTED_LETTERS.sub(lambda m: re.sub(r"[.\-_·•*]", "", m.group(0)), t)
    return t


# ------------------------------------------------------------------------------------------------ detectors

def _luhn_ok(digits: str) -> bool:
    if not 13 <= len(digits) <= 19:
        return False
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d *= 2
            d -= 9 if d > 9 else 0
        total += d
        alt = not alt
    return total % 10 == 0


def _card(m: re.Match) -> str:
    digits = re.sub(r"\D", "", m.group(0))
    if _luhn_ok(digits):
        return "[card]"
    return "[number]" if len(digits) >= 6 else m.group(0)


def _phone(m: re.Match) -> str:
    s = m.group(0)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s.strip()):
        return s            # an ISO date is structure, not a phone number
    digits = re.sub(r"\D", "", s)
    return "[phone]" if len(digits) >= 7 else s


def _ipv6(m: re.Match) -> str:
    s = m.group(0)
    if "::" in s or s.count(":") >= 4:
        return "[ip]"
    return s            # h:m:s style times


_CRED_WORDS = (r"password|passwd|passwort|pass\s?word|passcode|pass\s?code|pass\s?phrase|pwd|pin(?:\s?code|\s?number)?|"
               r"secret(?:\s?key)?|token|api[\s_-]?key|apikey|access[\s_-]?key|private[\s_-]?key|credentials?|cvv2?|cvc|otp|"
               r"security\s+code|mot\s+de\s+passe|contrase(?:ñ|n)a|kennwort|senha|пароль|密码|パスワード")
_ID_LABELS = (r"ssn|social\s+security(?:\s+number)?|sin|nino|ni\s+number|national\s+(?:insurance|id|identity)(?:\s+(?:number|no\.?|card))?|"
              r"passport(?:\s+(?:number|no\.?))?|licen[cs]e(?:\s+plate)?(?:\s+(?:number|no\.?))?|number\s+plate|plate|"
              r"driver'?s?\s+licen[cs]e|tax\s+id|tin|ein|dni|nif|nie|bsn|curp|aadhaar|cpf|cnp|personnummer|steuer-?id|"
              r"account(?:\s+(?:number|no\.?))?|acct|routing(?:\s+(?:number|no\.?))?|sort\s?code|iban|bic|swift(?:\s+code)?|"
              r"id(?:\s+(?:number|no\.?))?|member(?:ship)?\s+(?:number|id)|policy(?:\s+(?:number|no\.?))?|"
              r"insurance\s+(?:number|id)|reference(?:\s+number)?|case\s+(?:number|no\.?)|vin|imei|serial(?:\s+(?:number|no\.?))?")
_MONTHS = (r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|"
           r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?|janvier|f[ée]vrier|mars|avril|mai|juin|juillet|ao[uû]t|septembre|"
           r"octobre|novembre|d[ée]cembre|januar|februar|m[äa]rz|juni|juli|oktober|dezember|enero|febrero|marzo|abril|mayo|"
           r"junio|julio|agosto|septiembre|octubre|noviembre|diciembre")
_DATE_CORE = (rf"(?:(?:{_MONTHS})\.?\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+\d{{2,4}}|"
              rf"\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?(?:{_MONTHS})\.?,?\s+\d{{2,4}}|"
              rf"(?:{_MONTHS})\.?\s+\d{{4}}|\d{{1,2}}/\d{{1,2}}/\d{{2,4}}|\d{{1,2}}\.\d{{1,2}}\.\d{{4}})")
_DATE_BODY = rf"(?:{_DATE_CORE}|\d{{1,4}}\s?[/.\-]\s?\d{{1,2}}\s?[/.\-]\s?\d{{1,4}}|\d{{4}})"
_STREET_WORDS = (r"street|st|avenue|ave|road|rd|boulevard|blvd|lane|ln|drive|dr|court|ct|way|terrace|ter|place|pl|plaza|"
                 r"highway|hwy|parkway|pkwy|square|sq|trail|close|crescent|cres|row|walk|circle|cir|alley|"
                 r"strasse|stra(?:ß|ss)e|str|weg|gasse|platz|allee|ring|ufer|damm|rue|avenue|chemin|impasse|boulevard|"
                 r"calle|avenida|avda|paseo|camino|carrer|via|viale|corso|piazza|vicolo|strada|rua|travessa|"
                 r"ulica|ul|gatan|v[äa]gen|gata|straat|laan|plein")
_TLDS = (r"com|net|org|edu|gov|mil|io|co|uk|de|fr|ru|cn|info|biz|me|dev|app|ai|xyz|ly|us|ca|au|in|jp|es|it|nl|se|ch|eu|tv|"
         r"cc|online|site|top|club|shop|tech|cloud|link|click|pw|tk|ml|ga|cf|gq")
_DOT = r"(?:\.|\[\.\]|\(\.\)|\{\.\}|\s?\[dot\]\s?|\s?\(dot\)\s?|\s+dot\s+)"
_DOT_WORD = r"(?:\[\.\]|\(\.\)|\{\.\}|\s?\[dot\]\s?|\s?\(dot\)\s?|\s+dot\s+)"
_AT_SYM = r"\s*(?:@|\[at\]|\(at\)|\{at\}|\s+\[at\]\s+)\s*"
_LOCAL = r"[\w+'-]+(?:(?:\.|\s+dot\s+|\[dot\]|\(dot\))[\w+'-]+)*"
_DOMAIN_SPACED = r"[\w-]+(?:\s*(?:\.|\[dot\]|\(dot\)|\s+dot\s+)\s*[\w-]+)+"
_AUTH = r"[\w.+-]+(?::[^\s@/]*)?@"


@dataclass(frozen=True)
class Detector:
    name: str
    rx: Pattern[str]
    repl: str | Callable[[re.Match], str]


def _d(name: str, pattern: str, repl: str | Callable[[re.Match], str], flags: int = re.IGNORECASE) -> Detector:
    return Detector(name, re.compile(pattern, flags), repl)


# Order matters: structured shapes first, generic digit and name rules last.
DETECTORS: list[Detector] = [
    _d("url", rf"(?:(?:https?|hxxps?|ftps?|sftp|ssh|wss?|file|smb|ldaps?)\s?:\s?/{{2,3}}|www\.)[^\s\"'<>]+", "[url]"),
    _d("email_word",
       rf"{_LOCAL}\s*(?:@|\[at\]|\(at\)|\{{at\}})\s*[\w-]+(?:\s*(?:\.|\[dot\]|\(dot\)|\s+dot\s+)\s*[\w-]+)+", "[email]"),
    _d("email_plain_at",
       r"[\w+'-]+(?:(?:\.|\s+dot\s+|\[dot\]|\(dot\))[\w+'-]+)*\s+at\s+[\w-]+(?:\s+dot\s+[\w-]+)+", "[email]"),
    _d("handle", r"(?<![\w])@[\w.]{2,}", "[handle]"),
    _d("domain", rf"\b[a-z0-9-]+(?:(?:\.|\[\.\]|\(\.\))[a-z0-9-]+)*(?:\.|\[\.\]|\(\.\))(?:{_TLDS})\b(?:/[^\s\"'<>]*)?", "[url]"),
    _d("win_path", r"\b[a-z]:[\\/][^\s\"'<>|]*", "[path]"),
    _d("unc_path", r"\\\\[^\s\"'<>|]+", "[path]"),
    _d("posix_path", r"(?<![\w:/.\[])(?:~|\.{1,2})?/(?:[\w.\-~@]+/)*[\w.\-~@]+|~[\\/][^\s\"'<>|]*", "[path]"),
    _d("aws_key", r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA|ANPA|AIPA)[A-Z0-9]{12,}\b", "[key]", 0),
    _d("vendor_key", r"\b(?:gh[pousr]_|github_pat_|glpat-|xox[abprs]-|sk-|sk_live_|sk_test_|pk_live_|pk_test_|rk_live_|"
                     r"AIza|ya29\.|hf_|npm_|pypi-|SG\.|shpat_)[\w.\-]{8,}", "[key]"),
    _d("jwt", r"\beyJ[\w-]{3,}\.[\w-]{3,}(?:\.[\w-]*)?", "[key]"),
    _d("credential",
       rf"\b(?:{_CRED_WORDS})\b(?:\s*(?:is|was|are|=|:|-|est|es|ist|é|equals|=>)\s*|\s+)[^\s,;]+", "[hidden]"),
    _d("key_value", r"\b[\w.-]*(?:password|passwd|pwd|secret|token|apikey|api_key|auth|key|sig|signature)[\w.-]*\s*[=:]\s*\S+",
       "[hidden]"),
    _d("dob", rf"\b(?:dob|d\.o\.b\.?|date\s+of\s+birth|birth\s?date|birthday|born(?:\s+on|\s+in)?|geboren(?:\s+am)?|"
              rf"n[ée]e?\s+le|nacido\s+el|nata?\s+il)\b[:\s]*(?:is\s+|was\s+)?(?:the\s+)?{_DATE_BODY}", "[dob]"),
    _d("id_labelled", rf"\b(?:{_ID_LABELS})\b[\s:#]*(?:is\s+|=\s*)?[a-z0-9]*\d[a-z0-9 -]*\d?\b", "[id]"),
    _d("ssn", r"(?<!\d)\d{3}[ -]\d{2}[ -]\d{4}(?!\d)|(?<!\d)\d{3}[ -]\d{3}[ -]\d{3}(?!\d)", "[id]"),
    _d("ni_number", r"\b[a-z]{2}\s?\d{2}\s?\d{2}\s?\d{2}\s?[a-d]\b", "[id]"),
    _d("iban", r"\b[a-z]{2}\d{2}(?:\s?[a-z0-9]{4}){2,7}(?:\s?[a-z0-9]{1,4})?\b", "[iban]"),
    _d("bic", r"\b[A-Z]{4}[A-Z]{2}[A-Z0-9]{2}(?:[A-Z0-9]{3})?\b(?=\s*(?:[,.;)]|$))", "[bic]", 0),
    _d("mac", r"\b(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}\b", "[mac]"),
    _d("ipv6", r"(?<![\w:])(?:[0-9a-f]{0,4}:){2,7}[0-9a-f]{0,4}(?![\w:])", _ipv6),
    _d("ipv4", r"(?<![\d.])\d{1,3}(?:(?:\.|\[\.\])\d{1,3}){3}(?![\d.]?\d)", "[ip]"),
    _d("card", r"(?<![\d])\d(?:[ .\-]?\d){12,18}(?![\d])", _card),
    _d("po_box", r"\bp\.?\s?o\.?\s?box\s*\d+\b|\bpostfach\s*\d+\b|\bapartado\s*\d+\b", "[address]"),
    _d("address_number_first",
       rf"\b\d{{1,6}}[a-z]?(?:-\d{{1,4}})?\s+(?:[a-z0-9'.-]+\s+){{0,3}}(?:{_STREET_WORDS})\b\.?(?:\s+(?:n|s|e|w|ne|nw|se|sw)\b\.?)?"
       r"(?:\s*,?\s*(?:apt|apartment|unit|suite|ste|flat|#)\s*\.?\s*[\w-]+)?", "[address]"),
    _d("address_street_first",
       rf"\b(?:{_STREET_WORDS})\b\.?\s+(?:de\s+(?:la\s+)?|del\s+|des\s+|di\s+)?[a-zà-ÿ'.-]+(?:\s+[a-zà-ÿ'.-]+){{0,2}},?\s*\d{{1,5}}[a-z]?\b", "[address]"),
    _d("address_compound",
       r"\b[a-zà-ÿ-]+(?:stra(?:ß|ss)e|str\.|weg|gasse|platz|allee|ufer|damm|gatan|vägen|straat|laan)\s*\d{1,4}[a-z]?\b", "[address]"),
    _d("zip_us", r"(?<![\d-])\d{5}(?:-\d{4})?(?![\d-])", "[zip]"),
    _d("zip_uk", r"\b[a-z]{1,2}\d[a-z\d]?\s*\d[a-z]{2}\b", "[zip]"),
    _d("zip_ca", r"\b[a-z]\d[a-z]\s?\d[a-z]\d\b", "[zip]"),
    _d("phone", r"(?<![\w])\+?\(?\d[\d\s().\-]{5,}\d(?![\w])", _phone),
    _d("spelled_digits", rf"\b(?:(?:{_DIGIT_WORDS})(?:[\s,.\-]+|\b)){{6,}}", "[phone]"),
    _d("date_full", rf"\b{_DATE_CORE}\b", "[date]"),
    _d("digits", r"(?<!\d)\d{6,}(?!\d)", "[number]"),
    _d("long_token", r"\b[A-Za-z0-9+/_=\-]{24,}\b", "[key]"),
    _d("hex_token", r"\b(?:[0-9a-f]{2}[:\-]?){10,}\b", "[key]"),
]

DETECTOR_NAMES = tuple(d.name for d in DETECTORS)


def mask_detectors(text: str, detectors: Iterable[Detector] | None = None) -> str:
    t = text
    for det in (DETECTORS if detectors is None else detectors):
        t = det.rx.sub(det.repl, t)
    return t


# ------------------------------------------------------------------------------------------------ names

_STOP = frozenset("""
i i'm i've i'll i'd a an and are as at be but by can could did do does don't doesn't didn't for from had has have he her
here hers him his how if in is it it's its just let like may me might more most my no not now of off ok okay on one or
our out please should so some sorry sure than thank thanks that that's the their them then there these they this those to
too up us was we were what when where which while who whom whose why will with would yes yeah you your you're
hi hello hey dear good great fine nice well also actually maybe perhaps however but because since after before again
today tomorrow yesterday tonight morning evening monday tuesday wednesday thursday friday saturday sunday january february
march april may june july august september october november december
iris user assistant windows chrome python google spotify discord steam ollama usb gpu cpu ram api url http https json
ok sms tv pc ui ai fpga wifi gps pdf html css sql pm am
""".split())
_SENT_END = re.compile(r"[.!?:;\n]\s*$|^\s*$|[\]\)\"']\s*$")
_WORD = re.compile(r"[^\W\d_][\w'’\-]*", re.UNICODE)
_TITLE_CUE = re.compile(r"\b(?:dr|mr|mrs|ms|mx|miss|prof|professor|sir|dame|rev|fr|capt|sgt|lt|col|gen|herr|frau|señor|sra|mme|mlle|"
                        r"doctor|dear|attn|attention)\b\.?\s+([^\W\d_][\w'’\-]*(?:\s+[^\W\d_][\w'’\-]*)?)", re.IGNORECASE)
_REL_CUE = re.compile(
    r"\b(?:my|our|his|her|their|your)\s+(?:wife|husband|partner|spouse|son|daughter|kid|child|mother|mom|mum|father|dad|brother|"
    r"sister|uncle|aunt|cousin|grandma|grandpa|grandmother|grandfather|friend|boss|manager|colleague|coworker|neighbou?r|"
    r"landlord|doctor|dentist|therapist|lawyer|teacher|tutor|girlfriend|boyfriend|fianc[eé]e?|roommate|nanny|vet|"
    r"accountant|banker|mechanic|plumber|electrician)\s+(?:is\s+|named\s+|called\s+)?([^\W\d_][\w'’\-]*)", re.IGNORECASE)
_VERB_CUE = re.compile(r"\b(?:call|text|email|e-mail|message|tell|ask|remind|meet|visit|named|called|cc|"
                       r"with|from|for|to|see|about|of|by|at|and|between|ping|dm|thank|thanks|hi|hello|hey|dear)\s+"
                       r"(?=([a-z][\w'’\-]{2,})\b(?:\s+([a-z][\w'’\-]{2,})\b)?)", re.IGNORECASE)
_ACRONYM_OK = frozenset({"iris", "usb", "gpu", "cpu", "ram", "api", "url", "http", "https", "json", "sms", "pdf", "html", "css",
                         "sql", "wifi", "fpga", "gps", "tv", "pc", "ui", "ai", "ok", "pm", "am", "tts", "stt", "vad", "uart",
                         "ssh", "dns", "vpn", "lan", "usb-c", "os", "id"})
_VERB_CUE_SKIP = frozenset({"the", "a", "an", "me", "you", "him", "her", "them", "us", "it", "that", "this", "my", "your",
                            "now", "later", "today", "tomorrow", "tonight", "yesterday", "work", "home", "school", "dinner",
                            "lunch", "breakfast", "coffee", "tea", "music", "news", "weather", "time", "more", "less", "free",
                            "sure", "real", "once", "twice", "good", "bad", "all", "each", "every", "some", "any", "one",
                            "two", "three", "most", "many", "much", "what", "when", "how", "why", "who", "where", "which",
                            "if", "so", "be", "do", "go", "get", "see", "try", "use", "run", "set", "turn", "open", "play",
                            "check", "stop", "start", "show", "find", "make", "take", "give", "look", "say", "tell"})


# Common lower-case words that may follow a cue word ("to turn", "with the", "for me"); anything else after a cue is
# treated as a possible name and masked (over-masking is the design).
_VERB_CUE_SKIP = _VERB_CUE_SKIP | frozenset("""
a an the this that these those my your our his her their its me you him them us it them
and or but if so as at by in on of off out up down over under into onto with from for to about than then
am are is was were be been being do does did done have has had having will would can could shall should may might must
go going went gone come coming came get getting got give gave take took make made let put set run ran turn turned
open close start stop play pause skip pick drop send sent read write look watch listen hear say said tell told ask asked
check find found show showed use used want wanted need needed try tried keep kept bring brought buy bought pay paid
call called text texted email emailed wait waited remind reminded remember forget help helped know knew think thought
feel felt like love hate see saw meet met leave left stay stayed sit stand walk drive ride fly eat ate drink drank sleep
cook clean fix build print printing finish finished cancel schedule book order change move save delete add remove
lights light door window kitchen bedroom bathroom garage garden house home office room car bike bus train flight
phone laptop computer screen music song songs movie film show video photo photos picture pictures file files folder
email emails message messages mail letter package parcel delivery bill bills rent loan bank card money cash tax taxes
meeting meetings appointment appointments event party dinner lunch breakfast supper coffee tea water food drink
time times day days week weeks month months year years hour hours minute minutes second seconds noon midnight night
today tomorrow tonight yesterday morning afternoon evening later soon early late again always never often
monday tuesday wednesday thursday friday saturday sunday weekend
here there where when why how what who which whose whom whether while until since after before during
all any both each every few many more most much none other another such own same some something anything nothing
everything someone anyone everyone nobody somebody anybody everybody
one two three four five six seven eight nine ten first second third last next previous new old big small little long
good bad best better worse great nice fine well sure okay right wrong true false real free full empty busy ready
work works working job jobs school class classes study homework project projects report reports task tasks list lists
note notes plan plans idea ideas thing things stuff way ways place places people person man woman kid kids friend friends
""".split())


def _is_name_token(tok: str) -> bool:
    low = tok.lower().rstrip("'’s") if tok.lower().endswith(("'s", "’s")) else tok.lower()
    if low in _STOP or len(tok) < 2:
        return False
    return tok[0].isupper()


def mask_names(text: str, names: Iterable[str] = ()) -> str:
    """Conservative capitalised-name masking, independent of stored facts. Cue words (titles, relationships, "call X")
    mask lower-case names too. A bare one or two word sample is masked outright."""
    t = text
    for n in sorted({x for x in names if x and len(x) >= 2}, key=len, reverse=True):
        t = re.sub(rf"(?<!\w){re.escape(n)}(?!\w)", "[name]", t, flags=re.IGNORECASE)
    t = _TITLE_CUE.sub(lambda m: m.group(0)[:m.start(1) - m.start(0)] + "[name]", t)
    t = _REL_CUE.sub(lambda m: m.group(0)[:m.start(1) - m.start(0)] + "[name]", t)

    spans: list[tuple[int, int]] = []
    for m in _VERB_CUE.finditer(t):
        w = m.group(1).lower()
        if w in _VERB_CUE_SKIP or w in _STOP:
            continue
        end = m.end(1)
        if m.group(2) and m.group(2).lower() not in _VERB_CUE_SKIP and m.group(2).lower() not in _STOP:
            end = m.end(2)                              # "dana whitfield": a two-word lower-case name
        spans.append((m.start(1), end))
    for st, en in sorted(set(spans), reverse=True):
        t = t[:st] + "[name]" + t[en:]
    out: list[str] = []
    pos = 0
    toks = list(_WORD.finditer(t))
    for i, m in enumerate(toks):
        tok = m.group(0)
        before = t[:m.start()]
        in_bracket = before.count("[") > before.count("]")
        start = bool(_SENT_END.search(before[-3:])) or not before.strip()
        mask = False
        if not in_bracket and _is_name_token(tok):
            if not start:
                mask = True
            else:
                nxt = toks[i + 1].group(0) if i + 1 < len(toks) else ""
                after = t[m.end():m.end() + 3]
                if (nxt[:1].isupper() and nxt.lower() not in _STOP) or after.startswith(("'s", "’s", ",")):
                    mask = True
        if not in_bracket and tok.isupper() and len(tok) >= 4 and tok.lower() not in _ACRONYM_OK and tok.lower() not in _STOP:
            mask = True
        if mask:
            out.append(t[pos:m.start()])
            out.append("[name]")
            pos = m.end()
    out.append(t[pos:])
    res = "".join(out)
    res = re.sub(r"(?:\[name\][\s.]*){2,}", "[name] ", res).strip() if "[name] [name]" in res or "[name][name]" in res else res
    # Short leftovers: after removing every [mask] token, one or two plain words may remain ("[phone] dana whitfield").
    # Unless they are all stop words they are masked (over-masking is the design); a bare sample becomes one [name].
    stripped = re.sub(r"\[[a-z]+\]", " ", res)
    leftover = re.findall(r"\S+", stripped)
    if 0 < len(leftover) <= 2 and all(re.fullmatch(r"[^\W\d_'’.\-]+[.!?,]?", w) for w in leftover):
        words = [re.sub(r"[.!?,]+$", "", w) for w in leftover]
        if not all(w.lower() in _STOP for w in words):
            if "[" not in res:
                return "[name]"
            for w in words:
                if w.lower() not in _STOP:
                    res = re.sub(rf"(?<![\w\[]){re.escape(w)}(?![\w\]])", "[name]", res, count=1)
    return res


# ------------------------------------------------------------------------------------------------ final scan

_RESIDUE: tuple[tuple[str, Pattern[str]], ...] = (
    ("digit_run", re.compile(r"\d{6,}")),
    ("digit_groups", re.compile(r"\d(?:[ .\-/]?\d){8,}")),
    ("at_sign", re.compile(r"@")),
    ("password_word", re.compile(r"pass\s?(?:word|wd|code|phrase)|passwort|\bpwd\b|\bpin\s?(?:code|number|is|=|:)|\bcvv|\bcvc\b|"
                                 r"\bsecret\b|api[\s_-]?key|private[\s_-]?key|\bcredentials?\b|mot\s+de\s+passe|contrase(?:ñ|n)a|"
                                 r"kennwort|пароль|密码", re.IGNORECASE)),
    ("key_shape", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{10,}|gh[pousr]_\w|github_pat_|\bxox[abprs]-|\bsk-\w|\bsk_(?:live|test)_|"
                             r"\beyJ[\w-]{3,}\.|\bAIza\w|\bglpat-|[A-Za-z0-9+/_=\-]{24,}")),
    ("scheme", re.compile(r"(?:https?|hxxps?|ftps?|file|ssh|smb)\s?:\s?/", re.IGNORECASE)),
    ("ipv4", re.compile(r"(?<![\d.])\d{1,3}(?:\[?\.\]?\d{1,3}){3}(?![\d.]?\d)")),
    ("spelled_digits", re.compile(rf"\b(?:(?:{_DIGIT_WORDS})\b[\s,.\-]*){{6,}}", re.IGNORECASE)),
    ("mac_or_ipv6", re.compile(r"(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}|[0-9a-f]{0,4}::[0-9a-f]{0,4}", re.IGNORECASE)),
    ("path_drive", re.compile(r"\b[A-Za-z]:[\\/]|\\\\\w|(?:^|\s)~[\\/]|/(?:home|users|usr|var|etc)/", re.IGNORECASE)),
)


def scan(text: str, residue: Iterable[tuple[str, Pattern[str]]] | None = None) -> list[str]:
    """Names of every residue check the (already masked) text still trips. Empty list = clean."""
    t = str(text or "")
    return [name for name, rx in (_RESIDUE if residue is None else residue) if rx.search(t)]


# ------------------------------------------------------------------------------------------------ public API

@dataclass
class Redaction:
    text: str                      # masked text, '' when dropped
    dropped: bool = False
    reasons: list[str] = field(default_factory=list)
    confidence: str = "high"       # high | low
    masked: int = 0


def _mask_ratio(masked: str) -> tuple[int, float]:
    marks = len(re.findall(r"\[[a-z]+\]", masked))
    words = max(1, len(re.findall(r"\S+", masked)))
    return marks, marks / words


def redact_result(text: str, names: Iterable[str] | None = None, *, cap: int = 1500) -> Redaction:
    """Mask, final-scan, and drop on any residue or low confidence. Never raises: an error drops the sample."""
    try:
        folded = fold(text)
        masked = mask_names(mask_detectors(folded), names or ())
        residue = scan(masked)
        marks, ratio = _mask_ratio(masked)
        if residue:
            return Redaction("", True, residue, "low", marks)
        if ratio > LOW_CONFIDENCE_RATIO and marks >= 3:
            return Redaction("", True, ["low_confidence"], "low", marks)
        return Redaction(masked[:cap], False, [], "high", marks)
    except Exception:  # noqa: BLE001 - fail closed: a redaction bug must never leak a sample
        return Redaction("", True, ["error"], "low", 0)


def redact(text: str, names: Iterable[str] | None = None, *, cap: int = 1500) -> str:
    """The masked text, or '' when the sample was dropped (fail closed)."""
    return redact_result(text, names, cap=cap).text
