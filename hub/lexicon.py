"""Personal lexicon (R3-10a): owner terms plus conservative ASR post-correction of the Moonshine transcript.

Privacy: terms come ONLY from owner-typed sources (manual entries, courses, address book, scenes, vault titles).
Mail senders and calendar attendees are refused (no profiling). Data lives in the local SQLite ``lexicon`` table,
which is listed in ``inventory.OWNER_TABLES`` so the Privacy wipe and export cover it; :func:`wipe` also exists
for direct use. Correction logs only the replaced fragments (never the whole transcript).

Correction rule (precision over recall): an n-gram (1-3 tokens) is replaced by a lexicon term only if it is not
already a term, is not a high-frequency dictionary word, has the same phonetic key as the term, and a normalized
edit similarity of at least ``MIN_SIM``. Owner-typed spoken variants match exactly (case-insensitive).
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import time

from hub import memory

log = logging.getLogger("iris.lexicon")

ALLOWED_SOURCES = frozenset({"manual", "course", "address_book", "scene", "vault"})
MIN_SIM = 0.7
MIN_FUZZY_LEN = 5
MAX_NGRAM = 3
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9'’]*")

# High-frequency words never rewritten by fuzzy matching (the "original is a common word" guard).
COMMON_WORDS = frozenset("""
the be to of and a in that have it for not on with he as you do at this but his by from they we say her she or an
will my one all would there their what so up out if about who get which go me when make can like time no just him
know take people into year your good some could them see other than then now look only come its over think also
back after use two how our work first well way even new want because any these give day most us is are was were
been being has had did does done said made went came taken gave got put set let run read write wrote right left
call called calls need needs find found tell told ask asked feel felt try tried leave mean means keep kept begin
began show shown hear heard play played move moved live lived believe hold held bring brought happen happened
stand stood lose lost pay paid meet met include included continue follow stop stopped create open opened walk
walked win won offer remember love consider appear buy wait serve die send expect build stay fall cut reach kill
remain common hammer hammers summer number numbers member members center letter letters better butter matter
water paper power tower flower lower slower faster later rather father mother brother other another either
neither together whether weather feather leather cover color colour mirror error terror honor humor major minor
motor doctor actor factor sector vector tutor visitor monitor mentor senator window yellow fellow hollow
shallow mellow narrow arrow sparrow tomorrow borrow sorrow today yesterday morning evening night noon week month
class classes course courses lecture lectures labs exam exams quiz quizzes homework project projects essay
report reports meeting meetings office hours schedule calendar reminder reminders alarm timer timers
music song songs light lights lamp lamps door doors lock locks scene scenes kitchen bedroom bathroom garage
tennis crisis irish price prize prise rice rise rose nose noise voice choice police notice service
please thanks thank sorry hello hey okay yes yeah nope maybe sure fine great nice cool bad best worst same
basis basic different small large big little long short high low early late old young hot cold warm
""".split())

_SCHEMA = """CREATE TABLE IF NOT EXISTS lexicon (
    id INTEGER PRIMARY KEY AUTOINCREMENT, written TEXT NOT NULL UNIQUE COLLATE NOCASE,
    variants TEXT NOT NULL DEFAULT '[]', phonemes TEXT, source TEXT NOT NULL, created REAL NOT NULL)"""

_FOLD = {"c": "k", "q": "k", "z": "s", "d": "t", "g": "k", "b": "p", "v": "f"}
_DROP = {"y", "w", "h", "v"}


def _conn() -> sqlite3.Connection:
    conn = memory._connect()
    conn.execute(_SCHEMA)
    # R3-10b: the owner-typed spoken form ("say it like this"). Additive migration; old rows keep NULL.
    if "spoken" not in {r["name"] for r in conn.execute("PRAGMA table_info(lexicon)")}:
        conn.execute("ALTER TABLE lexicon ADD COLUMN spoken TEXT")
    return conn


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def phonetic_key(word: str) -> str:
    """Compact Metaphone-like key: folds common ASR confusions, keeps first letter and consonant skeleton."""
    w = re.sub(r"[^a-z]", "", word.lower())
    if not w:
        return ""
    for a, b in (("ph", "f"), ("ck", "k"), ("kn", "n"), ("wr", "r"), ("gh", ""), ("sch", "sk"), ("sh", "x"),
                 ("ch", "x"), ("th", "t"), ("wh", "w"), ("qu", "kw"), ("x", "ks")):
        w = w.replace(a, b)
    if not w:
        return ""
    out: list[str] = []
    for c in w[1:]:
        c = _FOLD.get(c, c)
        if c in "aeiou" or c in _DROP:
            continue
        if not out or out[-1] != c:
            out.append(c)
    return _FOLD.get(w[0], w[0]) + "".join(out)


def _distance(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def similarity(a: str, b: str) -> float:
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return 0.0
    return 1.0 - _distance(a, b) / max(len(a), len(b))


# ------------------------------------------------------------------ store

def add(written: object, variants: object = (), source: str = "manual", phonemes: str | None = None) -> bool:
    """Add or update a term. Returns True if stored. Refuses sources outside ALLOWED_SOURCES (mail, calendar)."""
    if source not in ALLOWED_SOURCES:
        raise ValueError(f"lexicon source {source!r} is not allowed; owner-typed sources only")
    w = str(written or "").strip()
    if not 2 <= len(w) <= 80 or not any(c.isalnum() for c in w):
        return False
    vs = sorted({str(v).strip() for v in (variants or ()) if str(v).strip() and len(str(v)) <= 80})
    conn = _conn()
    try:
        with conn:
            cur = conn.execute("SELECT id, variants FROM lexicon WHERE written=?", (w,)).fetchone()
            if cur:
                vs = sorted(set(vs) | set(json.loads(cur["variants"])))
                conn.execute("UPDATE lexicon SET variants=?, phonemes=COALESCE(?, phonemes) WHERE id=?",
                             (json.dumps(vs), phonemes, cur["id"]))
            else:
                conn.execute("INSERT INTO lexicon (written, variants, phonemes, source, created) VALUES (?,?,?,?,?)",
                             (w, json.dumps(vs), phonemes, source, time.time()))
    finally:
        conn.close()
    return True


_SPOKEN_CTRL = re.compile("[" + chr(0) + "-" + chr(31) + chr(127) + "-" + chr(159) + "]+")
MAX_SPOKEN = 80


def clean_spoken(spoken: object) -> str:
    """An owner-typed pronunciation respelling: control characters stripped, whitespace folded, length capped."""
    return " ".join(_SPOKEN_CTRL.sub(" ", str(spoken or "")).split())[:MAX_SPOKEN]


def set_spoken(written: object, spoken: object, source: str = "manual") -> bool:
    """"Say it like this": store how ``written`` is pronounced (creates the term if new). An empty ``spoken``
    clears the override. Owner-typed only, like every other lexicon write."""
    w = str(written or "").strip()
    sp = clean_spoken(spoken)
    if not sp:
        conn = _conn()
        try:
            with conn:
                return conn.execute("UPDATE lexicon SET spoken=NULL WHERE written=?", (w,)).rowcount > 0
        finally:
            conn.close()
    if not add(w, source=source):
        return False
    conn = _conn()
    try:
        with conn:
            conn.execute("UPDATE lexicon SET spoken=? WHERE written=?", (sp, w))
    finally:
        conn.close()
    return True


def pronunciations() -> dict[str, str]:
    """``{written: spoken}`` for every entry with an owner-typed spoken form (what the TTS cleaner applies)."""
    conn = _conn()
    try:
        return {r["written"]: r["spoken"] for r in conn.execute(
            "SELECT written, spoken FROM lexicon WHERE spoken IS NOT NULL AND spoken != ''")}
    finally:
        conn.close()


def seed(source: str, terms: list[str]) -> int:
    """Bulk-add owner-typed terms from one allowed source. Returns how many were stored."""
    return sum(1 for t in terms if add(t, source=source))


def seed_local() -> int:
    """Seed from the owner's own course and scene tables (typed by the owner). Never mail or calendar."""
    n = 0
    conn = memory._connect()
    try:
        for table, source, cols in (("courses", "course", ("code", "name")), ("scenes", "scene", ("title",))):
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                for row in conn.execute(f"SELECT {', '.join(cols)} FROM {table}").fetchall():
                    n += seed(source, [str(v) for v in row if v])
    finally:
        conn.close()
    return n


def entries() -> list[dict]:
    conn = _conn()
    try:
        return [{"written": r["written"], "variants": json.loads(r["variants"]), "source": r["source"],
                 "spoken": r["spoken"]}
                for r in conn.execute("SELECT written, variants, source, spoken FROM lexicon ORDER BY id")]
    finally:
        conn.close()


def wipe() -> int:
    """Delete every lexicon entry. (The Privacy wipe also clears this table via OWNER_TABLES.)"""
    conn = _conn()
    try:
        with conn:
            return conn.execute("DELETE FROM lexicon").rowcount
    finally:
        conn.close()


# ------------------------------------------------------------------ correction

def _fuzzy_ok(term: str) -> bool:
    n = _norm(term)
    return len(n) >= MIN_FUZZY_LEN and n.isalpha()


def correct(text: str, *, entries_: list[dict] | None = None, common: frozenset[str] = COMMON_WORDS) -> str:
    """Return ``text`` with lexicon corrections applied (unchanged on any failure or empty lexicon)."""
    return correct_with_spans(text, entries_=entries_, common=common)[0]


def correct_with_spans(text: str, *, entries_: list[dict] | None = None,
                       common: frozenset[str] = COMMON_WORDS) -> tuple[str, list[dict]]:
    """Like :func:`correct` but also returns the correction spans (offsets into the ORIGINAL text)."""
    if not text:
        return text, []
    try:
        ents = entries() if entries_ is None else entries_
        if not ents:
            return text, []
        written_norm = {_norm(e["written"]) for e in ents}
        toks = list(_TOKEN.finditer(text))
        max_n = max([MAX_NGRAM] + [len(v.split()) for e in ents for v in e["variants"]])
        spans: list[dict] = []
        i = 0
        while i < len(toks):
            hit = None
            for n in range(min(max_n, len(toks) - i), 0, -1):
                group = toks[i:i + n]
                if any(text[group[k].end():group[k + 1].start()].strip() for k in range(n - 1)):
                    continue  # punctuation between tokens: not one phrase
                span = text[group[0].start():group[-1].end()]
                rep = _match(span, [g.group() for g in group], ents, written_norm, common)
                if rep:
                    hit = {"start": group[0].start(), "end": group[-1].end(), "original": span,
                           "replacement": rep}
                    i += n
                    break
            if hit:
                spans.append(hit)
            else:
                i += 1
        if not spans:
            return text, []
        out, pos = [], 0
        for sp in spans:
            out.append(text[pos:sp["start"]])
            out.append(sp["replacement"])
            pos = sp["end"]
        out.append(text[pos:])
        _log(spans)
        return "".join(out), spans
    except Exception:  # noqa: BLE001 - a lexicon fault must never lose the owner's transcript
        log.exception("lexicon correction failed; transcript left unchanged")
        return text, []


def _match(span: str, words: list[str], ents: list[dict], written_norm: set[str],
           common: frozenset[str]) -> str | None:
    joined = _norm(span)
    if not joined or (len(words) == 1 and joined in written_norm):
        return None
    lower = [w.lower() for w in words]
    # 1. owner-typed spoken variants: exact match, even for common-looking phrases.
    for e in ents:
        for v in e["variants"]:
            if _norm(v) == joined:
                return e["written"]
    # 2. fuzzy: never rewrite a high-frequency dictionary word, or a phrase containing one.
    if joined in common or any(w in common for w in lower):
        return None
    if not joined.isalpha() or len(joined) < MIN_FUZZY_LEN:
        return None
    key = phonetic_key(joined)
    best: tuple[float, str] | None = None
    for e in ents:
        if not _fuzzy_ok(e["written"]):
            continue
        sn = _norm(e["written"])
        if phonetic_key(sn) != key:
            continue
        s = similarity(joined, sn)
        if s >= MIN_SIM and (best is None or s > best[0]):
            best = (s, e["written"])
    return best[1] if best else None


def _log(spans: list[dict]) -> None:
    for sp in spans:
        log.info("lexicon: corrected %r -> %r at [%d:%d]", sp["original"], sp["replacement"], sp["start"], sp["end"])
    try:
        from hub import trace
        detail = ";".join(f"{s['start']}-{s['end']}:{s['original']}>{s['replacement']}" for s in spans)[:300]
        with trace.span("asr.lexicon", corrections=len(spans), spans=detail):
            pass
    except Exception:  # noqa: BLE001 - tracing is best-effort
        log.debug("trace span for lexicon failed", exc_info=True)
