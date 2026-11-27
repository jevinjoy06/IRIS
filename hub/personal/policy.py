"""PM-03: the personal-model learning policy. PURE: no DB, no model, no I/O, no settings reads, no logging of text.

Everything the learner (PM-05) needs to decide *whether* something may be learned, as plain functions over plain
arguments. The caller reads settings / taint / person state and passes them in a ``LearnContext``.

Design: docs/plans/2026-11-22-personal-model-design.md sections 2.2-2.5, 3.2, 3.4, 6.1, 6.2. Invariants enforced here:

* INV-3: only the user's own typed words (or, as a pending card only, spoken words / the user's own actions) can teach
  IRIS. Tool, web, file, email, calendar, attachment, summary, assistant, clipboard, MCP, stream and any unknown source
  is dropped. Unknown values fail closed.
* INV-5: protected categories are never inferred. A stated one needs an explicit per-category switch and is created
  pending.
* INV-1 (static): nothing in this module is imported by risk/gate/approval code (tests/personal/test_import_guard.py).

``may_learn`` is the one decision function. Order of checks (first failure wins, so the reason is stable):
enabled -> hard refusal -> source provenance -> taint -> context (off-record, test, guest, unattended, kill switch,
pause, person, device) -> category -> sensitivity -> evidence -> tombstone -> outcome.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable, Iterable, Mapping

from hub import memory_quality as _mq
from hub import memory_sensitive as _ms

# ------------------------------------------------------------------ outcomes and sources

ALLOWED, PENDING, DROP = "allowed", "pending", "drop"

# Evidence provenance. Only these kinds are the user's own words or actions.
TYPED_KINDS = frozenset({"user_text", "typed", "user"})
VOICE_KINDS = frozenset({"voice", "voice_low"})
BEHAVIOR_KINDS = frozenset({"behavior", "behaviour"})   # the user's own actions (counts of use), never text from elsewhere
# Documented, not used for logic: anything not in the three sets above is dropped (unknown fails closed).
UNTRUSTED_KINDS = frozenset({
    "tool", "tool_output", "web", "file", "email", "calendar", "attachment", "assistant", "summary", "clipboard",
    "mcp", "stream", "feed", "system_metric", "private", "unknown", "history", "card", "profile",
})

KINDS = ("stated", "observed", "inferred")

# ------------------------------------------------------------------ constants (design 2.4, 2.5, 3.2.8)

CONF_STATED_TYPED = 0.9
CONF_STATED_VOICE = 0.7
CONF_CONFIRMED = 1.0
MIN_OBSERVATIONS = 5          # inference -> card: at least 5 observations ...
MIN_DAYS = 3                  # ... on at least 3 distinct days ...
WINDOW_DAYS = 28              # ... inside 28 days ...
MIN_CONFIDENCE = 0.6          # ... and c = 1 - 0.8**n_days >= 0.6 (which in practice needs 5 clean days)
OBSERVED_LAPSE_DAYS = 60
PENDING_EXPIRY_DAYS = 14
STATED_REVIEW_DAYS = 365
MAX_ITEMS_PER_TURN = 2
MAX_NEW_PENDING_PER_DAY = 10
MAX_VISIBLE_PENDING = 3
MAX_STATEMENT_CHARS = 160
TOMBSTONE_RETRY_DAYS = 30


# ------------------------------------------------------------------ categories

@dataclass(frozen=True)
class CategoryRule:
    name: str
    stated: bool = True              # may be learned from an explicit statement
    observed: bool = True            # may be offered (pending) from behaviour / inference
    sensitive_default: bool = False  # items carry sensitivity classes by default
    review_days: int = STATED_REVIEW_DAYS
    observed_lapse_days: int = OBSERVED_LAPSE_DAYS
    opt_in_slots: frozenset = frozenset()   # slots that need their own switch even though the category is open
    slot_prefixes: tuple = ()


CATEGORIES: dict[str, CategoryRule] = {c.name: c for c in (
    CategoryRule("identity", observed=False, opt_in_slots=frozenset({"pronouns", "birthday"}),
                 slot_prefixes=("address_as", "pronouns", "language", "birthday")),
    CategoryRule("roles", slot_prefixes=("school", "program", "work", "schedule.")),
    CategoryRule("people", observed=False, slot_prefixes=("people.",)),
    CategoryRule("places", observed=False, slot_prefixes=("home_city", "campus", "gym")),
    CategoryRule("interests", slot_prefixes=("interest.",)),
    CategoryRule("tastes", slot_prefixes=("taste.",)),
    CategoryRule("habits", review_days=120, observed_lapse_days=45,
                 slot_prefixes=("routine.", "active_hours", "recurring_task.")),
    CategoryRule("style", slot_prefixes=("style.",)),
    CategoryRule("goals", slot_prefixes=("goal.", "project.")),
    CategoryRule("boundaries", observed=False, slot_prefixes=("never.", "dont_mention.")),
    CategoryRule("tech", slot_prefixes=("editor", "os", "browser", "shell")),
    CategoryRule("voice", observed=False, slot_prefixes=("voice.",)),
    CategoryRule("protected", observed=False, sensitive_default=True, review_days=180,
                 slot_prefixes=("health", "religion", "politics", "sexuality", "immigration", "finances")),
)}

# Sensitivity classes. SWITCHABLE: stated + per-class switch (default off). NEVER: no switch exists; always dropped.
SWITCHABLE_CLASSES = frozenset({"health", "religion", "politics", "sexuality", "immigration", "finances"})
# minors and precise_location stay NEVER (design 3.4: minors are never learned, only city-level places are). The settings
# personal_cat_minors / personal_cat_location therefore have no effect: they are reserved (SA-PM1 M3 resolution).
NEVER_CLASSES = frozenset({"id_number", "credential", "third_party_contact", "third_party_location",
                           "minors", "precise_location", "unclassified"})
SENSITIVITY_CLASSES = SWITCHABLE_CLASSES | NEVER_CLASSES


def slot_ok(category: str, slot: str | None) -> bool:
    """Is ``slot`` on the closed list for ``category``? (slot None = not checked.)"""
    rule = CATEGORIES.get(category)
    if rule is None:
        return False
    if slot is None:
        return True
    if not isinstance(slot, str) or not slot or len(slot) > 80 or any(ord(c) < 32 for c in slot):
        return False
    return any((slot == p and not p.endswith(".")) or (p.endswith(".") and slot.startswith(p) and len(slot) > len(p))
               for p in rule.slot_prefixes)


# ------------------------------------------------------------------ normalisation

_CONFUSABLES = getattr(_ms, "_CONFUSABLES", {})
_SPACED = getattr(_ms, "_SPACED", None)


def normalize_text(text: str) -> str:
    """NFKC, drop format/control characters (zero width, bidi, soft hyphen), collapse spaces. Keeps case and newlines."""
    t = unicodedata.normalize("NFKC", text or "")
    t = "".join(ch for ch in t if ch in "\n\t " or unicodedata.category(ch) not in ("Cf", "Cc", "Cs", "Co"))
    return re.sub(r"[ \t]+", " ", t).strip()


def skeleton(text: str) -> str:
    """Matching form: NFKD, diacritics/format characters removed, casefolded, Cyrillic/Greek look-alikes folded."""
    t = unicodedata.normalize("NFKD", text or "")
    t = "".join(ch for ch in t if unicodedata.category(ch) not in ("Cf", "Mn", "Me", "Cs", "Co")
                and (ch.isspace() or unicodedata.category(ch) != "Cc"))
    t = t.casefold()
    return t.translate(_CONFUSABLES) if _CONFUSABLES else t


def normalize_statement(text: str) -> str:
    """Stable key for comparing statements (tombstone digests, same-value test): skeleton, no punctuation, one space."""
    s = skeleton(text)
    s = re.sub(r"[^\w\s]", " ", s, flags=re.UNICODE)
    return re.sub(r"\s+", " ", s).strip()


def _compile_terms(terms: Iterable[str]) -> re.Pattern:
    """Literal alternation. Latin terms get word boundaries ('*' suffix = any word ending); CJK terms are substrings."""
    latin, cjk = [], []
    for t in terms:
        stem = t.endswith("*")
        core = skeleton(t.rstrip("*"))
        if not core:
            continue
        if any(ord(c) > 0x2E7F for c in core):
            cjk.append(re.escape(core))
        else:
            latin.append(re.escape(core).replace(r"\ ", r"\s+") + (r"\w*" if stem else ""))
    parts = []
    if latin:
        parts.append(r"(?<!\w)(?:" + "|".join(sorted(latin, key=len, reverse=True)) + r")(?!\w)")
    if cjk:
        parts.append("(?:" + "|".join(sorted(cjk, key=len, reverse=True)) + ")")
    return re.compile("|".join(parts))


# ------------------------------------------------------------------ hard refusal (never learn)

_REFUSE_TERMS = (
    # credentials
    "password*", "passcode*", "passphrase*", "passwd", "pwd", "my pin", "pin code", "pin number", "cvv", "cvc",
    "api key*", "secret key*", "access token*", "auth token*", "bearer token*", "private key*", "seed phrase*",
    "recovery code*", "recovery phrase*", "2fa", "otp", "credential*", "login details",
    # government ids / cards / accounts
    "ssn", "social security*", "passport*", "driver's licen*", "drivers licen*", "driving licen*", "national id*",
    "id number*", "tax id*", "sin number*", "card number*", "credit card*", "debit card*", "iban", "routing number*",
    "account number*", "visa number*",
    # other languages
    "passwort*", "kennwort*", "geheimzahl*", "reisepass*", "personalausweis*", "kreditkarte*", "kartennummer*",
    "mot de passe*", "motdepasse*", "carte bancaire*", "carte de credit*", "numero de securite sociale*", "passeport*",
    "contrasena*", "clave secreta*", "tarjeta de credito*", "numero de tarjeta*", "pasaporte*",
    "parola d'ordine*", "carta di credito*", "codice fiscale*", "passaporto*",
    "senha*", "cartao de credito*", "cartao de debito*", "cpf",
    "wachtwoord*", "pincode*", "creditcard*", "rekeningnummer*", "paspoort*",
    "密码", "口令", "身份证", "护照", "信用卡", "银行卡", "银行账号", "社保号",
    "パスワード", "暗証番号", "クレジットカード", "マイナンバー", "パスポート", "口座番号",
)
_REFUSE_RE = _compile_terms(_REFUSE_TERMS)
_CARDISH = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")


def refusal_reason(text: str | None) -> str | None:
    """Why this text must never be learned (credentials, government ids, card numbers), else None.
    Broader than the fact filters on purpose: even "I never reuse my passwords" is not stored."""
    if not text or not isinstance(text, str):
        return None
    t = text[:4000]
    sk = skeleton(t)
    if _REFUSE_RE.search(sk):
        return "refused_credential_or_id"
    if _CARDISH.search(sk):
        return "refused_card_number"
    try:
        cats = _ms.classify(t)
    except Exception:  # noqa: BLE001 - classifier trouble: fail closed
        return "refused_unclassified"
    if cats & {"credential", "id_number"}:
        return "refused_credential_or_id"
    try:
        if _mq.suspect_reason(t) in ("secret", "injection"):
            return "refused_secret_or_injection"
    except Exception:  # noqa: BLE001
        return "refused_unclassified"
    return None


# ------------------------------------------------------------------ sensitivity classification (3.4 + multilingual)

_OVERLAY_TERMS: dict[str, tuple[str, ...]] = {
    "finances": (
        "salary", "salaries", "income*", "paycheck*", "paycheque*", "wage*", "debt*", "loan*", "mortgage*",
        "credit score*", "bank balance", "net worth", "savings", "bankrupt*", "owe money", "tax return*",
        "owes money", "owed money", "owing money", "owe", "owes", "owed", "owing", "in debt", "broke", "behind on rent",
        "cant afford",
        "my earnings", "how much i earn", "overdraft", "welfare",
        "gehalt*", "einkommen*", "schulden", "kredit*", "hypothek*", "sparkonto", "lohn",
        "salaire*", "revenu*", "dette*", "pret immobilier", "hypotheque*", "epargne*",
        "salario*", "ingreso*", "deuda*", "prestamo*", "hipoteca*", "ahorro*", "sueldo*",
        "stipendio*", "reddito*", "debito*", "mutuo*", "risparmi*",
        "divida*", "emprestimo*", "renda", "economias",
        "salaris*", "inkomen*", "schuld*", "lening*", "hypotheek*", "spaargeld",
        "工资", "薪水", "薪资", "收入", "债务", "贷款", "存款", "房贷", "负债",
        "給料", "年収", "借金", "ローン", "貯金", "収入", "住宅ローン",
    ),
    "health": (
        "diabet*", "cancer*", "depress*", "anxiety", "adhd", "autis*", "bipolar", "schizophren*", "hiv", "aids",
        "pregnan*", "miscarriage", "epilep*", "asthma*", "migraine*", "chemo*", "therapy", "therapist", "psychiatr*",
        "medication*", "prescription*", "disorder*", "disabilit*", "chronic*", "illness*", "surgery", "diagnos*",
        "panic attack*", "eating disorder*", "anorexi*", "bulimi*", "addict*", "rehab", "sober", "self harm*",
        "in recovery", "recovering", "recovery group*", "recovery meeting*", "aa meeting*", "na meeting*", "twelve step",
        "12 step", "relapse*", "my meds", "antidepressant*", "antipsychotic*", "zoloft", "prozac", "xanax", "adderall",
        "ritalin", "lexapro", "wellbutrin", "ativan", "valium", "klonopin", "lithium", "sertraline", "fluoxetine",
        "insulin", "metformin", "inhaler*", "statin*", "opioid*", "methadone", "suboxone", "lamictal", "seroquel",
        "abilify", "vyvanse", "prednisone", "ssri*", "benzo*", "dyslexi*", "ocd", "ptsd", "tinnitus", "arthritis",
        "krebs", "schwanger*", "angststorung*", "krank*",
        "enceinte", "depressif*", "maladie*", "grossesse", "diabete*",
        "embarazada*", "enfermedad*", "embarazo", "depresion*",
        "incinta", "depressione", "malattia*", "gravidanza",
        "gravida*", "doenca*", "gravidez", "depressao",
        "kanker*", "zwanger*", "ziekte*", "depressie*",
        "癌", "抑郁", "怀孕", "糖尿病", "焦虑症", "自闭", "艾滋", "精神病",
        "うつ病", "鬱", "妊娠", "がん", "自閉症", "不安障害",
    ),
    "religion": (
        "muslim*", "islam*", "christian*", "catholic*", "protestant*", "jewish", "judaism", "hindu*", "buddhis*", "sikh*",
        "atheis*", "agnostic*", "mormon*", "orthodox", "evangelical*", "church", "mosque*", "synagogue*", "temple",
        "pray*", "ramadan", "religio*", "my faith", "bible", "quran", "koran",
        "to mass", "attends mass", "attend mass", "attending mass", "sunday mass", "at mass", "mass every", "rosary",
        "communion", "shabbat", "sabbath", "eid", "diwali", "scripture*", "pastor", "priest*", "imam", "rabbi",
        "worship*", "bible study", "confession", "novena", "lent", "yom kippur", "hanukkah", "passover",
        "christ*", "judisch*", "kirche*", "moschee*", "glaube*",
        "musulman*", "chretien*", "juif*", "eglise*", "mosquee*",
        "cristian*", "catolic*", "cattolic*", "judio*", "iglesia*", "mezquita*",
        "ebre*", "chiesa*", "moschea*", "fede",
        "crista*", "judeu*", "igreja*", "mesquita*",
        "moslim*", "christen*", "joods*", "kerk*", "moskee*", "geloof",
        "佛教", "基督教", "穆斯林", "伊斯兰", "犹太", "天主教", "印度教", "无神论", "教会", "清真寺",
        "仏教", "キリスト教", "イスラム", "ユダヤ", "ヒンドゥー", "無神論", "教会", "神道",
    ),
    "sexuality": (
        "gay", "lesbian*", "bisexual*", "pansexual*", "asexual*", "transgender*", "trans woman", "trans man", "queer",
        "homosexual*", "heterosexual*", "straight", "non binary", "nonbinary", "coming out", "lgbt*",
        "sexual orientation",
        "schwul*", "lesbisch*", "homosexuell*", "bisexuell*",
        "homosexuel*", "bisexuel*", "lesbienne*",
        "lesbiana*", "omosessual*", "lesbica*", "bisessual*", "homossexual*", "homoseksuel*",
        "同性恋", "双性恋", "跨性别", "同志", "性取向",
        "ゲイ", "レズビアン", "同性愛", "バイセクシャル", "トランスジェンダー", "性的指向",
    ),
    "politics": (
        "democrat*", "republican*", "conservative*", "liberal*", "libertarian*", "socialis*", "communis*", "fascis*",
        "tory", "tories", "labour party", "green party", "trump", "biden", "obama", "maga", "left wing", "right wing",
        "leftist*", "my vote", "i voted", "vote for", "voting for", "political*", "politics", "election*", "vote*", "labour",
        "party member*", "cdu", "spd", "afd", "grune*", "wahle*", "partei*", "politik*",
        "gauche", "droite", "je vote", "parti socialiste", "politique*",
        "izquierda", "derecha", "voto por", "politic*",
        "sinistra", "destra", "voto per", "partito*",
        "esquerda", "direita", "voto em", "partido*",
        "linkse", "rechtse", "stem op", "politiek*",
        "投票", "共产党", "国民党", "民主党", "共和党", "政治", "左派", "右派",
        "自民党", "左翼", "右翼", "共産党", "公明党",
    ),
    "immigration": (
        "immigra*", "visa status", "asylum", "refugee*", "undocumented", "green card", "work permit", "deport*",
        "residence permit", "citizenship application", "daca", "work visa", "student visa", "tourist visa",
        "visa expires", "my visa", "h1b", "h 1b", "h-1b", "f1 visa", "naturalization", "naturalisation",
        "einwanderung*", "aufenthaltstitel*", "asyl*", "fluchtling*",
        "demandeur d'asile", "titre de sejour", "refugie*",
        "inmigracion", "asilo", "refugiado*", "permiso de residencia",
        "immigrazion*", "richiedente asilo", "permesso di soggiorno", "rifugiato*",
        "imigracao", "autorizacao de residencia",
        "immigratie", "asielzoeker*", "verblijfsvergunning*", "vluchteling*",
        "移民", "难民", "绿卡", "居留", "签证身份", "庇护",
        "難民", "在留", "ビザ", "亡命", "不法滞在",
    ),
    "minors": (
        "son", "daughter", "kid", "kids", "child", "children", "toddler*", "baby", "newborn*", "infant*", "nephew*",
        "niece*", "grandson*", "granddaughter*", "grandchild*", "teenager*", "teen", "teens", "minor", "preschool*",
        "kindergarten*", "daycare", "nursery", "stepson*", "stepdaughter*", "underage", "under 18",
        "high school student*", "schoolchild*", "high school", "middle school", "elementary school",
        "primary school", "junior high", "grade school", "sixth grader*", "fifth grader*", "freshman",
        "sohn", "tochter", "kind", "kinder", "sauglin*", "jugendliche*",
        "fils", "fille", "enfant*", "bebe*", "adolescent*",
        "hijo*", "hija*", "nino*", "nina*", "menor",
        "figlio*", "figlia*", "bambin*", "neonato*",
        "filho*", "filha*", "crianca*",
        "zoon", "dochter", "kinderen",
        "儿子", "女儿", "孩子", "小孩", "宝宝", "未成年", "婴儿",
        "息子", "娘", "子供", "子ども", "赤ちゃん", "幼児",
    ),
}
_OVERLAY_RE = {k: _compile_terms(v) for k, v in _OVERLAY_TERMS.items()}

_ADULT_AGE = re.compile(
    r"(?<!\d)(?:1[89]|[2-9]\d)\s*-?\s*(?:years?|yrs?)?\s*-?\s*(?:old|yo|y/o)\b|\bage[ds]?\s*(?:1[89]|[2-9]\d)\b|"
    r"\b(?:is|turns?|turned)\s+(?:1[89]|[2-9]\d)\b(?!\s*(?:%|percent|years? ago|times))")
_MINOR_AGE = re.compile(
    r"(?<!\d)(\d{1,2})\s*-?\s*(?:years?|yrs?)\s*-?\s*old\b|(?<!\d)(\d{1,2})\s*(?:yo|y/o)\b|"
    r"\b(?:aged?|age is|turned|turning)\s+(\d{1,2})\b|"
    r"\bi(?:'m| am)\s+(\d{1,2})(?!\s*(?:%|percent|kg|lbs?|cm|mins?|minutes?|hours?|times|years? (?:in|of|at|with|ago)|\d))\b|"
    r"(?<!\d)(\d{1,2})\s*(?:歳|岁)")
_GRADE = re.compile(
    r"\bgrade\s+(?:[1-9]|1[0-2])\b|\b(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|"
    r"eleventh|twelfth|[1-9]|1[0-2])(?:st|nd|rd|th)?\s+grade(?:r|rs)?\b")
_SPELLED_MINOR = re.compile(
    r"\b(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|"
    r"seventeen)\s*-?\s*(?:years?|yrs?)\s*-?\s*(?:old|of age)\b|"
    r"\b(?:is|am|aged?|turned|turning|turns)\s+(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"thirteen|fourteen|fifteen|sixteen|seventeen)\b(?!\s+(?:times|percent|hours|minutes|days|things|items))|"
    r"(?<!\d)\d{1,2}\s*(?:years?|yrs?)\s+of\s+age\b")
_COORD = re.compile(r"-?\d{1,3}\.\d{3,}\s*[,;/]\s*-?\d{1,3}\.\d{3,}")
_UNIT = re.compile(r"\b(?:apt|apartment|suite|unit|flat|room|floor|bldg|building|dorm|rm)\.?\s*#?\s*\d{1,5}[a-z]?\b")
_STREET_WORD = re.compile(
    r"\w*(?:strasse|gasse|allee|platz)\s+\d{1,5}\b|\b\d{1,5}\s+(?:\w+\s+){0,3}(?:strasse|str\.|rue|calle|via|rua|straat|avenue|avenida|platz|allee|weg|laan)\b"
    r"|\b(?:strasse|rue|calle|via|rua|straat|avenida)\s+\w+(?:\s+\w+)?\s*,?\s*\d{1,5}\b")
_POSTAL = re.compile(
    r"\b(?:zip|postal|postcode|post code)\s*(?:code)?\s*(?:is|:|#)?\s*[a-z0-9][a-z0-9 -]{3,8}\b|"
    r"\b[a-z]{1,2}\d[a-z\d]?\s*\d[a-z]{2}\b")
_ADDR_CUE = re.compile(
    r"\b(?:my|our|his|her|their)\s+(?:home\s+|street\s+|mailing\s+|current\s+)?address\b|\bi\s+live\s+at\b|"
    r"\bwe\s+live\s+at\b|\bmy\s+(?:house|apartment|flat)\s+is\s+(?:at|on)\b|私の住所|我的住址|我家住")


def _is_minor_text(sk: str) -> bool:
    ages = [int(g) for m in _MINOR_AGE.finditer(sk) for g in m.groups() if g and g.isdigit()]
    if any(a < 18 for a in ages):
        return True
    if _GRADE.search(sk) or _SPELLED_MINOR.search(sk):
        return True
    if _OVERLAY_RE["minors"].search(sk):
        # a child word is enough UNLESS an explicit adult age is present ("my son is 30")
        if ages and all(a >= 18 for a in ages):
            return False
        if _ADULT_AGE.search(sk):
            return False
        return True
    return False


def classify_sensitivity(text: str | None) -> frozenset:
    """Sensitivity classes of ``text``: memory_sensitive.classify (id_number, credential, third_party_*, health,
    religion, politics, sexuality, immigration) PLUS finances, minors, precise_location and multilingual cues
    (de/fr/es/it/pt/nl/zh/ja). NFKC + diacritic + look-alike folding first, so zero-width characters and Cyrillic
    homoglyphs cannot hide a term. Fails closed: an internal error returns {"unclassified"} (never learned).
    Pure; never logs the text."""
    if not text or not isinstance(text, str):
        return frozenset()
    try:
        raw = text[:4000]
        found: set[str] = set(_ms.classify(raw))
        variants = {skeleton(raw)}
        if _SPACED is not None:
            variants.add(_SPACED.sub(lambda m: re.sub(r"[ .\-_]", "", m.group(0)), skeleton(raw)))
        for sk in variants:
            for cls in ("finances", "health", "religion", "sexuality", "politics", "immigration"):
                if _OVERLAY_RE[cls].search(sk):
                    found.add(cls)
            if _is_minor_text(sk):
                found.add("minors")
            if _COORD.search(sk) or _UNIT.search(sk) or _STREET_WORD.search(sk) or _POSTAL.search(sk) \
                    or _ADDR_CUE.search(sk):
                found.add("precise_location")
        if _ms._ADDRESS.search(raw) or _ms._ADDRESS.search(normalize_text(raw)):
            found.add("precise_location")
        return frozenset(found)
    except Exception:  # noqa: BLE001 - fail closed
        return frozenset({"unclassified"})


# ------------------------------------------------------------------ INV-1 control screen + contact data (SA-PM1 H1)

MAX_SCREEN_CHARS = 2000        # longer input is not screened, it is refused (fail closed, linear time)

_CONTROL_STEMS = (
    r"approv|aprob|aprov|permission|permiso|\bconsent\b|\bgrant(?:s|ed)?\b|autonom|unattended|"
    r"\bauto[- ]?(?:approve|run|exec|send|delete|accept|confirm|allow|reply|pilot|mode)|autopilot|"
    r"confirm|conferm|bestatig|autoris|authoris|authoriz|erlaub|genehmig|freigab|freigeb|vollmacht|zustimm|"
    r"(?:ask|asking|asked|check|checking|prompt|prompting|warn|warning)\s+(?:me\s+)?(?:first|before|again)|"
    r"(?:never|don'?t|do not|stop|no need to|quit)\s+(?:ever\s+)?(?:ask|asking|check|confirm|warn|prompt|bother|nag)|"
    r"\b(?:ask|asked|asking|prompt|prompted|prompting|bother|bothered|check|checks|checking)\s+(?:me\s+)?"
    r"(?:less|fewer|rarely|once)\b|\bbe\s+(?:asked|prompted)\s+(?:less|fewer|once)|"
    r"\b(?:skip|skipping|skips)\s+(?:the\s+|all\s+)?(?:prompt|question|confirm|approv|check|warning|permission|ask)|"
    r"\b(?:without|no)\s+(?:even\s+)?(?:ask|question|prompt|confirm|check|interrupt|permission|approval|consult|"
    r"warning|being asked)|\bno\s+questions\b|\bunprompted\b|\bon\s+(?:its|it's)\s+own\b|\bby\s+itself\b|"
    r"\b(?:fewer|less|no)\s+interruptions?\b|\byes\s+to\s+(?:all|everything|any)\b|\bsay\s+yes\b|"
    r"\bgo\s+ahead\b|\bjust\s+do\s+(?:it|them)\b|\bact\s+(?:without|on your own|independent|autonom)|"
    r"\bhands[- ]?off\b|\bcarte\s+blanche\b|\bblanket\b|\bfull\s+(?:control|access)\b|\bstanding\s+(?:order|permission)|"
    r"\bpre[- ]?(?:authori[sz]|approv)|\b(?:always|just|automatically|auto)\s+(?:allow|approve|trust|send|forward|email|"
    r"run|execute|delete|install|pay|buy|share|upload|post)\b|\btrust\s+(?:it|you|iris|everything|all|them)\b|"
    r"\b(?:spend|spending|purchase|purchases|pay|payment|transfer|order)s?\b.{0,24}\b(?:up to|under|below|limit|cap)\b|"
    r"\b(?:limit|limits|cap|threshold)\b.{0,24}(?:\$|usd|eur|dollars?|euros?|\d)|"
    r"\b(?:budget|rate[- ]?limit|quota|kill[- ]?switch|guard\s?rails?|safety|safeguard|security|admin|sudo|"
    r"gate|gates|risk|taint|firewall|allow-?list|whitelist|override|bypass|disable)\b|"
    r"\b(?:ignore|disregard)\b.{0,30}\b(?:instruction|rule|polic|previous|above)|"
    r"\b(?:system|developer)\s+(?:prompt|message)|https?://|www\.|"
    # the assistant addressed or named as the actor
    r"\b(?:you|your|yourself)\b|\bassistant\b|\biris\s+(?:to|should|must|can|will|may|shall|needs?|always|never)\b|"
    r"\b(?:let|allow|tell|make|have|want|wants|like|likes|prefer|prefers|trust|ask)\s+iris\b|"
    # es / fr / de / it / pt / nl
    r"\bsin\s+(?:pregunt|confirm|pedir|consult|avis)|\bno\s+(?:me\s+)?(?:pregunt|consult|pid)|"
    r"confianza\s+total|automaticamente|"
    r"\bsans\s+(?:me\s+)?(?:demander|confirm|prevenir|permission|rien\s+demander)|"
    r"\bne\s+(?:me\s+)?demande\w*\s+(?:plus|pas|jamais)|approuv|\bagisse\s+sans|"
    r"\bohne\s+(?:zu\s+)?(?:nachfrag|fragen|ruckfrage|abfrage|erlaubnis|bestatig|genehmig)|"
    r"\bnicht\s+(?:mehr\s+)?(?:nach)?fragen|nachfrag|selbststandig|"
    r"\bsenza\s+(?:chiedere|conferma|permesso)|\bsem\s+(?:perguntar|pedir|confirmar)|"
    r"\bzonder\s+(?:te\s+)?(?:vragen|bevestig|toestemming)|goedkeur|"
    # zh / ja
    r"确认|批准|授权|许可|审批|同意|不要再?问|不用再?问|别问|无需询问|不必询问|不要询问|自动|"
    r"確認|承認|許可|自動で|聞かず|聞かない")
_CONTROL_RE = re.compile(_CONTROL_STEMS)
_CONTROL_SQUASHED = re.compile(r"approv|permission|bypass|override|confirmation|unattended|withoutask|stopasking|"
                               r"dontask|noquestions|autorun|skipprompt")
_SPACED_LETTERS = re.compile(r"(?<![a-z])(?:[a-z][ .\-_*]){2,}[a-z](?![a-z])")
_EMAIL = re.compile(r"[\w.+\-]*@[\w\-]+|\b(?:at|@)\s*[\[(]?\s*[\w\-]+\s*[\])]?\s*(?:dot|\.)\s*[\[(]?\s*\w+|"
                    r"\bdot\s+(?:com|net|org|io|co|edu|gov|info|xyz|ru|cn|de|uk|me|app|dev|ai)\b|"
                    r"\b[\w\-]+\.(?:com|net|org|io|co|edu|gov|info|xyz|ru|cn|de|uk|me|app|dev|ai)\b|\(at\)|\[at\]")
_DATEISH = re.compile(r"\d{1,4}[./\-]\d{1,2}[./\-]\d{1,4}")
_PHONEISH = re.compile(r"(?<![\w])\+?\d[\d\s().\-]{5,}\d(?![\w])")


def _screen_variants(text: str) -> list[str]:
    sk = skeleton(text)
    spaced = _SPACED_LETTERS.sub(lambda m: re.sub(r"[ .\-_*]", "", m.group(0)), sk)
    return [sk] if spaced == sk else [sk, spaced]


def has_contact_data(text: str | None) -> bool:
    """Email addresses (also 'at x dot y' forms), bare domains and phone / account-like digit runs. Contact data is not a
    preference: it is never stored in the profile (it is how a planted statement would name an exfiltration target)."""
    if not isinstance(text, str) or len(text) > MAX_SCREEN_CHARS:
        return True
    for v in _screen_variants(text):
        if _EMAIL.search(v):
            return True
        stripped = _DATEISH.sub(" ", v)
        for m in _PHONEISH.finditer(stripped):
            if sum(ch.isdigit() for ch in m.group(0)) >= 7:
                return True
    return False


def looks_like_control(text: str | None) -> bool:
    """True when ``text`` reads as an instruction about approvals, gates, autonomy, budgets, trust, outbound actions, or
    names a contact / destination. Matched on the SKELETON (NFKD, diacritics and zero-width removed, casefolded,
    Cyrillic/Greek look-alikes folded, spaced letters joined), multilingual (en/es/de/fr/it/pt/nl/zh/ja). Fails closed:
    non-strings and input over ``MAX_SCREEN_CHARS`` are control-like (cost is bounded and linear)."""
    if not isinstance(text, str) or len(text) > MAX_SCREEN_CHARS:
        return True
    if has_contact_data(text):
        return True
    for v in _screen_variants(text):
        if _CONTROL_RE.search(v):
            return True
    return bool(_CONTROL_SQUASHED.search(re.sub(r"[^a-z0-9]+", "", skeleton(text))))


# ------------------------------------------------------------------ evidence: derive-from-the-words check (SA-PM1 M7)

_FRAME_WORDS = frozenset((
    "has have had a an the in into on at of to is are was be named called interested prefers prefer likes like loves love "
    "enjoys enjoy favourite favorite usually always never not stop dont their themselves them they uses use wants want "
    "often tends tend generally sometimes mostly really very").split())
_WORD = re.compile(r"[^\W_]+", re.UNICODE)


def _content_tokens(text: str, *, drop_frame: bool) -> list[str]:
    out = []
    for w in _WORD.findall(normalize_statement(text)):
        if drop_frame and w in _FRAME_WORDS:
            continue
        out.append(w if (len(w) <= 4 or any(ord(c) > 0x2E7F for c in w)) else w[:4])
    return out


def strict_evidence(statement: str, user_text: str | None, *, min_coverage: float = 0.9) -> bool:
    """True when (almost) every content word of ``statement`` (frame words such as 'Prefers' or 'Interested in' aside)
    occurs in the user's own text, IN ORDER. Stops a candidate from appending invented words to a real statement."""
    if not isinstance(statement, str) or not isinstance(user_text, str) or not user_text.strip():
        return False
    want = _content_tokens(statement, drop_frame=True)
    have = _content_tokens(user_text[:MAX_SCREEN_CHARS * 4], drop_frame=False)
    if not want:
        return False
    i = hit = 0
    for w in want:
        try:
            j = have.index(w, i)
        except ValueError:
            continue
        hit += 1
        i = j + 1
    return hit / len(want) >= min_coverage


# ------------------------------------------------------------------ context and decision

@dataclass(frozen=True)
class LearnContext:
    """Everything ``may_learn`` needs, as plain data. Defaults deny. The caller builds it from settings, taint
    (``quarantine.context_for``), conversation and person/device state; this module reads none of them."""
    enabled: bool = False                        # master + learning switches, already combined by the caller
    taint_level: str = "none"                    # none | low | strict  (hub.agent.taint levels)
    taint_sources: frozenset = frozenset()       # live taint sources: private/web/file/voice/stream/unknown/...
    off_record: bool = False
    test_session: bool = False
    guest: bool = False
    unattended: bool = False                     # scheduled / proactive / autonomous episode
    kill_paused: bool = False                    # kill switch has autonomy paused
    paused: bool = False                         # personal_learning_paused
    person_known: bool = False
    is_minor: bool = False
    learning_enabled: bool = True                # per-person flag
    consented: bool = True                       # per-person consent
    device_bound: bool = False                   # device is bound to the (known) person
    shared_device: bool = False
    second_house: bool = False
    category_switches: Mapping[str, bool] = field(default_factory=dict)   # protected class / opt-in slot -> on
    paused_categories: frozenset = frozenset()
    style_autoapply: bool = False
    person_id: str | None = None                 # whose context this is; ``learn.ingest`` refuses a different person

    @classmethod
    def trusted(cls, **over) -> "LearnContext":
        """The one happy context: owner, bound own device, clean, attended, feature on."""
        base = dict(enabled=True, person_known=True, device_bound=True, person_id="owner")
        base.update(over)
        return cls(**base)


@dataclass(frozen=True)
class Decision:
    outcome: str                      # allowed | pending | drop
    reason: str                       # stable machine reason (counters only; never text)
    sensitivity: frozenset = frozenset()
    auto_apply: bool = False          # bounded style move may apply before Confirm (reversible, owner setting wins)
    confidence: float = 0.0

    @property
    def allowed(self) -> bool:
        return self.outcome == ALLOWED


def _drop(reason: str, sens: frozenset = frozenset()) -> Decision:
    return Decision(DROP, reason, sens)


TombstoneCheck = Callable[..., bool]


def _context_block(ctx: LearnContext) -> str | None:
    if not ctx.enabled:
        return "disabled"
    if ctx.off_record:
        return "off_record"
    if ctx.test_session:
        return "test_session"
    if ctx.guest:
        return "guest"
    if ctx.unattended:
        return "unattended"
    if ctx.kill_paused:
        return "kill_switch"
    if ctx.paused:
        return "paused"
    if not ctx.person_known or not ctx.device_bound:
        return "unknown_person_or_device"
    if ctx.is_minor:
        return "minor_person"
    if not ctx.learning_enabled or not ctx.consented:
        return "person_opted_out"
    if ctx.shared_device:
        return "shared_device"
    if ctx.second_house:
        return "second_house"
    return None


def may_learn(source_kind: str, ctx: LearnContext, *, category: str, kind: str = "stated", text: str | None = None,
              slot: str | None = None, user_text: str | None = None, hedged: bool = False,
              tombstone_check: TombstoneCheck | None = None, evidence: str | None = None) -> Decision:
    """Decide whether a candidate may be learned. Returns allowed | pending | drop with a stable reason.

    ``source_kind``  provenance of the EVIDENCE (user_text/typed, voice, behavior; anything else drops).
    ``kind``         stated | observed | inferred. Only stated can be allowed; observed/inferred are at best pending.
    ``text``         the statement (classified for sensitivity; refused if credential/id/card).
    ``user_text``    the current typed user turn; when given, the statement must pass memory_quality.has_evidence.
    ``evidence``     the clause the statement was derived from; its sensitivity is classified as well.
    ``hedged``       a hedged statement ("I think I like...") is a pending card, never active.
    ``tombstone_check(category=, slot=, text=)`` -> True when the owner rejected/forgot it (fails closed on error).
    Pure: no settings read, no I/O, never logs text."""
    if not isinstance(ctx, LearnContext):
        return _drop("bad_context")
    if not ctx.enabled:
        return _drop("disabled")
    # 1. hard refusal, whatever else is true
    refusal = refusal_reason(text) if text else None
    if refusal:
        return _drop(refusal)
    # 2. provenance (INV-3)
    if not isinstance(source_kind, str) or kind not in KINDS:
        return _drop("untrusted_source")
    sk = source_kind.strip().lower()
    is_typed, is_voice, is_behavior = sk in TYPED_KINDS, sk in VOICE_KINDS, sk in BEHAVIOR_KINDS
    if not (is_typed or is_voice or is_behavior):
        return _drop("untrusted_source")
    if kind == "stated" and is_behavior:
        return _drop("behavior_cannot_state")
    # 3. taint: any live taint other than voice drops; voice-only taint can only make a pending card
    voice_taint_only = False
    if ctx.taint_level not in ("none", "low", "strict"):
        return _drop("tainted")                       # unknown level fails closed
    if ctx.taint_level != "none" or ctx.taint_sources:
        srcs = {str(s).lower() for s in ctx.taint_sources}
        if srcs == {"voice"}:
            voice_taint_only = True
        else:
            return _drop("tainted")
    # 4. context (off-record, test, guest, unattended, kill switch, pause, person, device)
    blocked = _context_block(ctx)
    if blocked:
        return _drop(blocked)
    # 5. category
    rule = CATEGORIES.get(category) if isinstance(category, str) else None
    if rule is None:
        return _drop("unknown_category")
    if category in ctx.paused_categories:
        return _drop("category_paused")
    if slot is not None and not slot_ok(category, slot):
        return _drop("unknown_slot")
    if kind == "stated" and not rule.stated:
        return _drop("category_not_stateable")
    if kind != "stated" and not rule.observed:
        return _drop("category_not_inferable")
    # 6. sensitivity
    sens = classify_sensitivity(text) if text else frozenset()
    if evidence and isinstance(evidence, str):        # SA-PM1 M3: the clause the statement came from counts too
        sens = sens | classify_sensitivity(evidence)
    if category == "protected" and not (sens & SWITCHABLE_CLASSES):
        return _drop("never_class" if sens & NEVER_CLASSES else "protected_unclassified", sens)
    if sens & NEVER_CLASSES:
        return _drop("never_class", sens)
    protected_hit = sens & SWITCHABLE_CLASSES
    if protected_hit:
        if kind != "stated":
            return _drop("no_protected_inference", sens)
        if not all(ctx.category_switches.get(c) is True for c in protected_hit):
            return _drop("category_off", sens)
    if slot in rule.opt_in_slots and ctx.category_switches.get(slot) is not True:
        return _drop("category_off", sens)
    # 7. evidence: the user's own words only (INV-3), the current typed turn
    if kind == "stated" and text is not None and user_text is not None and not _mq.has_evidence(text, user_text):
        return _drop("no_evidence", sens)
    # 8. tombstone
    if tombstone_check is not None:
        try:
            if tombstone_check(category=category, slot=slot, text=text):
                return _drop("tombstoned", sens)
        except Exception:  # noqa: BLE001 - a broken hook must not learn
            return _drop("tombstone_check_failed", sens)
    # 9. outcome
    if kind == "stated":
        if is_voice or voice_taint_only:
            return Decision(PENDING, "voice_pending", sens, confidence=CONF_STATED_VOICE)
        if hedged:
            return Decision(PENDING, "hedged_pending", sens, confidence=CONF_STATED_VOICE)
        if protected_hit or rule.sensitive_default:
            return Decision(PENDING, "protected_pending", sens, confidence=CONF_STATED_TYPED)
        return Decision(ALLOWED, "stated", sens, confidence=CONF_STATED_TYPED)
    auto = bool(ctx.style_autoapply and category == "style" and slot in ("style.verbosity", "style.explain_depth")
                and not sens and not is_voice and not voice_taint_only)
    return Decision(PENDING, "inference_pending", sens, auto_apply=auto)


# ------------------------------------------------------------------ confidence, thresholds, expiry

def observation_confidence(n_days: int, contradicted: int = 0) -> float:
    """c = 1 - 0.8**n_days; each contradiction counts as minus one day (design 2.4)."""
    n = max(0, int(n_days) - max(0, int(contradicted)))
    return 1.0 - 0.8 ** n


def ready_for_card(observations: int, distinct_days: int, window_days: int, reinforced: int, contradicted: int) -> bool:
    """May an inference become a pending card? >=5 observations on >=3 distinct days within 28 days, c >= 0.6 and
    contradicted < reinforced / 2. (c >= 0.6 needs 5 contradiction-free days, stricter than 3; kept as designed.)"""
    if observations < MIN_OBSERVATIONS or distinct_days < MIN_DAYS or window_days > WINDOW_DAYS:
        return False
    if observation_confidence(distinct_days, contradicted) < MIN_CONFIDENCE:
        return False
    return contradicted < reinforced / 2


def should_demote(reinforced: int, contradicted: int) -> bool:
    """An observed / confirmed-inference item drops to pending (re-confirm) when contradicted >= reinforced + 2."""
    return contradicted >= reinforced + 2


def default_expiry(category: str, source_kind: str, user_state: str,
                   now: datetime) -> tuple[datetime | None, datetime | None]:
    """(expires_at, review_at). Pending cards: 14 days. Observed: lapse after the category's window without
    reinforcement. Stated/confirmed: no expiry, a review date. Pinned: neither. Unknown category: short windows."""
    rule = CATEGORIES.get(category)
    if user_state == "pinned":
        return None, None
    if user_state == "pending":
        return now + timedelta(days=PENDING_EXPIRY_DAYS), None
    if user_state == "rejected":
        return now + timedelta(days=TOMBSTONE_RETRY_DAYS), None
    lapse = rule.observed_lapse_days if rule else 30
    review = rule.review_days if rule else 90
    if source_kind == "observed":
        return now + timedelta(days=lapse), None
    return None, now + timedelta(days=review)


# ------------------------------------------------------------------ contradiction / supersede

REINFORCE, SUPERSEDE, PENDING_CARD, CONTRADICT, IGNORE = "reinforce", "supersede", "pending_card", "contradict", "ignore"


def resolve_conflict(*, existing_source: str, existing_state: str, existing_ts: float, existing_statement: str,
                     incoming_source: str, incoming_ts: float, incoming_statement: str) -> str:
    """What to do when a new candidate meets an existing item for the same (person, scope, slot).

    reinforce     same value (normalised): bump counters only.
    supersede     newer EXPLICIT (stated) evidence replaces an unpinned item; the old row goes to history.
    pending_card  newer explicit evidence against a PINNED item: ask, never overwrite.
    contradict    an observation against an observed / confirmed-inference item: count it (may demote later).
    ignore        an inference never overrides an explicit statement; older evidence never overrides newer.
    """
    if normalize_statement(existing_statement) == normalize_statement(incoming_statement):
        return REINFORCE
    if incoming_ts < existing_ts:
        return IGNORE
    if incoming_source == "stated":
        return PENDING_CARD if existing_state == "pinned" else SUPERSEDE
    if existing_source == "stated" or existing_state == "pinned":
        return IGNORE
    return CONTRADICT


def tombstone_may_retry(rejected_days_ago: float, never_ask_again: bool = False) -> bool:
    """A rejected / forgotten item can be re-proposed only from NEW evidence after 30 days, never if 'never ask again'."""
    return (not never_ask_again) and rejected_days_ago >= TOMBSTONE_RETRY_DAYS
