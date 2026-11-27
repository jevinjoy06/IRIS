"""ME-04: memory upkeep. Near-duplicate merge, importance decay and archive, as one bounded, reversible background job.

Off by default (setting ``memory_upkeep_enabled``, ADMIN_ONLY) and, once on, REPORT-ONLY until ``memory_upkeep_dry_run`` is
switched off. Nothing here ever deletes a fact or edits its text:

* MERGE: two facts that say the same thing (same normalised words, or one is the other plus a single word) collapse into
  the best one (core tier, stronger source, importance, corroboration, recency). The loser moves to ``tier='archive'`` with
  ``merged_into`` = the keeper; the keeper records ``merged_from`` (",12,15,"). Facts that differ in negation, a number /
  date / time word, a proper name, a contrast word (dislike, only, before ...) or tier/expiry scope are never merged.
  The keeper's ``sensitive`` flags become the union (the strictest) of the set.
* DECAY: importance falls with a half-life once a fact has gone unused for a grace period, never below a floor (user-stated
  facts keep a higher floor). Using a fact (``memory._bump_access``) re-weights it upward, capped.
* ARCHIVE: facts whose importance is under a threshold AND that are old AND unused move to ``archive`` (reversible).

Never touched: pinned facts, facts the user edited by hand (``update_fact`` sets ``user_edited``), facts younger than
``min_age_days``, core facts (never archived), expired facts. Fact text is DATA: it is only tokenised, never executed, and
is never written to a log, an activity row or the journal (ids, counts and numbers only). Every change is journaled in the
same transaction as the change, so a kill mid-run leaves a consistent state and the next run simply continues. Undo:
``python -m hub memory upkeep --undo <run_id>``.

The vectors of ME-01 are derived data keyed by fact id: a merge never edits ``content`` (so no vector is invalidated), and
archived facts are neither searched nor embedded (the existing ``tier != 'archive'`` filters).
"""
from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
import threading
import time
import unicodedata
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

log = logging.getLogger("iris.memory.upkeep")

SETTING_ENABLED = "memory_upkeep_enabled"
INTERVAL_S = 6 * 3600.0          # one run at most this often
POLL_S = 60.0
THROTTLE_S = 0.05                # pause between small write transactions
RUN_BUDGET_S = 60.0              # wall-clock cap for one run
STALE_RUN_S = 3600.0             # a 'running' row older than this is a crashed run
KEEPER_SOURCE_RANK = {"user_confirmed": 3, "user_said": 2, "legacy": 1, "inferred": 0, None: 1}
USER_SOURCES = ("user_said", "user_confirmed", "legacy")


@dataclass(frozen=True)
class Config:
    min_age_days: int = 14            # facts created more recently are never touched
    max_changes: int = 50             # facts merged away + archived per run
    max_decays: int = 500             # decay rows per run
    jaccard: float = 0.8              # token-set similarity for the lexical path
    use_embeddings: bool = False      # optional ME-01 rescoring (needs a loaded embedder + stored vectors)
    embed_cosine: float = 0.97
    decay_grace_days: int = 30        # unused this long before decay starts
    half_life_days: float = 90.0
    floor_user: float = 0.3           # user-stated / legacy facts never decay below this
    floor_inferred: float = 0.05
    archive_threshold: float = 0.15   # importance at or under this (and old and unused) archives
    archive_unused_days: int = 60
    reweight_bump: float = 0.02       # added on each recall hit
    cap_user: float = 0.9
    cap_inferred: float = 0.5
    cluster_posting_cap: int = 200    # a token in more facts than this is too common to find duplicates through


def config() -> Config:
    """Defaults, with the owner-tunable numbers read from settings (any failure: defaults)."""
    try:
        from hub import settings
        return replace(Config(), min_age_days=int(settings.get("memory_upkeep_min_age_days")),
                       max_changes=int(settings.get("memory_upkeep_max_changes")))
    except Exception:  # noqa: BLE001 - unreadable settings: the conservative defaults
        return Config()


def enabled() -> bool:
    try:
        from hub import settings
        return bool(settings.get(SETTING_ENABLED))
    except Exception:  # noqa: BLE001
        return False


def dry_run_setting() -> bool:
    try:
        from hub import settings
        return bool(settings.get("memory_upkeep_dry_run"))
    except Exception:  # noqa: BLE001 - unknown: report only
        return True


def reweight_bump() -> float:
    """Importance added on a recall hit; 0.0 unless the upkeep is enabled and applying (so default behaviour is unchanged)."""
    if not enabled() or dry_run_setting():
        return 0.0
    return config().reweight_bump


# ---------------------------------------------------------------------------------------------------------- schema
_FACT_COLUMNS = (
    ("pinned", "INTEGER NOT NULL DEFAULT 0"),       # the user pinned it: the upkeep never touches it
    ("user_edited", "INTEGER NOT NULL DEFAULT 0"),  # the user edited it by hand
    ("merged_into", "INTEGER"),                     # set on a fact archived by a merge: the keeper's id
    ("merged_from", "TEXT"),                        # on a keeper: ",12,15," (ids only)
    ("decay_at", "TEXT"),                           # last time decay was applied (ISO)
    ("archived_by", "TEXT"),                        # run id when the upkeep archived it (so undo only restores its own)
    ("rw_day", "TEXT"),                             # F6: UTC day of the last recall re-weight
    ("rw_day_bump", "REAL NOT NULL DEFAULT 0"),     # F6: importance added by re-weighting on rw_day
    ("rw_total", "REAL NOT NULL DEFAULT 0"),        # F6: lifetime importance added by re-weighting
)
_DDL = (
    "CREATE TABLE IF NOT EXISTS memory_upkeep_runs (run_id TEXT PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT, "
    "mode TEXT NOT NULL, state TEXT NOT NULL, scanned INTEGER NOT NULL DEFAULT 0, merged INTEGER NOT NULL DEFAULT 0, "
    "archived INTEGER NOT NULL DEFAULT 0, decayed INTEGER NOT NULL DEFAULT 0, error TEXT)",
    "CREATE TABLE IF NOT EXISTS memory_upkeep_journal (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, "
    "op TEXT NOT NULL, fact_id INTEGER NOT NULL, data TEXT NOT NULL DEFAULT '{}', undone INTEGER NOT NULL DEFAULT 0)",
    "CREATE INDEX IF NOT EXISTS idx_upkeep_journal_run ON memory_upkeep_journal(run_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_facts_merged_into ON facts(merged_into)",
    # F3: pairs that look like duplicates but differ in provenance / confirmation are NEVER merged, only listed (ids only)
    "CREATE TABLE IF NOT EXISTS memory_upkeep_conflicts (a INTEGER NOT NULL, b INTEGER NOT NULL, reason TEXT NOT NULL, "
    "run_id TEXT, PRIMARY KEY (a, b))",
    # F10: one apply run per database (a row, not a file: it lives and dies with the DB)
    "CREATE TABLE IF NOT EXISTS memory_upkeep_lock (id INTEGER PRIMARY KEY CHECK (id = 1), run_id TEXT NOT NULL, "
    "started_at TEXT NOT NULL)",
)
# A forgotten / deleted fact takes its merged-away copies with it (they hold its text) and drops out of its keeper's
# merged_from. Pure SQL so EVERY delete path (forget, REST, forget_last, expiry, wipe) is covered.
# F5: only members still ARCHIVED go with their keeper (a member the owner restored is theirs). F7: the journal rows and
# conflict pairs that mention a deleted fact (keeper or member) go too: they carry its sensitivity categories.
_TRIGGERS = (
    "DROP TRIGGER IF EXISTS upkeep_facts_del",
    "CREATE TRIGGER upkeep_facts_del AFTER DELETE ON facts BEGIN "
    "DELETE FROM facts WHERE merged_into = OLD.id AND tier = 'archive'; "
    "UPDATE facts SET merged_from = replace(merged_from, ',' || OLD.id || ',', ',') "
    "WHERE OLD.merged_into IS NOT NULL AND id = OLD.merged_into AND merged_from IS NOT NULL; END",
    "CREATE TRIGGER IF NOT EXISTS upkeep_facts_del_journal AFTER DELETE ON facts BEGIN "
    "DELETE FROM memory_upkeep_journal WHERE fact_id = OLD.id OR (op = 'merge_member' AND data LIKE '%\"keeper\":' || OLD.id || ',%'); "
    "DELETE FROM memory_upkeep_conflicts WHERE a = OLD.id OR b = OLD.id; END",
)
JOURNAL_RETENTION_DAYS = 90


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Additive, idempotent migration. Called from ``memory.init_db``."""
    from hub import memory
    for col, decl in _FACT_COLUMNS:
        memory._add_column(conn, "facts", col, decl)
    for ddl in _DDL:
        conn.execute(ddl)
    for trg in _TRIGGERS:
        conn.execute(trg)


# --------------------------------------------------------------------------------------------- duplicate detection
# SA-ME04 F1/F2: two facts merge only when their ORDERED token sequences are equal after dropping a tiny explicit set of
# filler words, punctuation, case and diacritics. There is no "one extra word" or bag-of-words rule: when either text has a
# content token the other lacks, or the words are in another order, the pair stays as two visible facts (the safe direction).
_STOP = frozenset("the a an is are am user users really very also".split())      # the whole filler list (tense words stay)
_NEG = frozenset((
    # English
    "not no never without none nobody nothing neither nor cannot cant dont doesnt isnt arent wasnt werent "
    "wont didnt hasnt havent hadnt couldnt shouldnt wouldnt aint "
    # German, French (n' elision splits to "n"), Spanish, Italian, Portuguese, Dutch
    "nicht kein keine keinen keinem keiner keines nie niemals nichts niemand "
    "ne n pas jamais rien aucun aucune personne "
    "nunca ningun ningunos ninguna ninguno nada nadie tampoco jamas "
    "non mai nessun nessuno nessuna niente "
    "nao nenhum nenhuma "
    "niet nooit geen niets").split())
_NEG_CHARS = frozenset("不没沒无無非未别")              # Chinese negation characters (they sit inside unsegmented runs)
_NEG_JA = ("ない", "ません", "なかった")               # Japanese negation endings
_NEG_SYMBOLS = frozenset("👎❌❎✗✘✖✕⛔🚫")
_POS_SYMBOLS = frozenset("👍✓✔✅☑👌")
_NUMWORDS = frozenset(("zero one two three four five six seven eight nine ten eleven twelve twenty thirty forty fifty "
                       "hundred thousand million first second third half double triple").split())
_TIMEWORDS = frozenset(("january february march april may june july august september october november december "
                        "monday tuesday wednesday thursday friday saturday sunday morning afternoon evening night "
                        "today tomorrow yesterday weekend weekday weekly daily monthly yearly annual noon midnight "
                        "am pm week month year").split())
_CONTRAST = frozenset(("dislike hate avoid before after always sometimes often rarely only except used formerly former "
                       "ex stopped quit started begin longer allergic hasnt anymore instead rather than but however "
                       "although unless until cancelled canceled cancel expired unlocked locked divorced separated "
                       "ended revoked").split())
_VETO_WORDS = _NUMWORDS | _TIMEWORDS | _CONTRAST
_TOK = re.compile(r"\w+|[^\w\s]", re.UNICODE)


def _stem(tok: str) -> str:
    if len(tok) > 4 and tok.endswith("ies"):
        return tok[:-3] + "y"
    if len(tok) > 3 and tok.endswith("s") and not tok.endswith("ss"):
        return tok[:-1]
    return tok


def _fold(tok: str) -> str:
    """Diacritics removed (comparison only: 'Zoe' == 'Zoë', but 'Zo' stays different from both)."""
    return "".join(c for c in unicodedata.normalize("NFD", tok) if unicodedata.category(c) != "Mn")


def _is_latin_letter(c: str) -> bool:
    return unicodedata.name(c, "").startswith(("LATIN", "DIGIT"))


@dataclass(frozen=True)
class Features:
    tokens: frozenset        # stemmed, folded content tokens (stop words and negations excluded)
    negs: int                # number of negation markers (words, CJK characters, symbols), any listed language
    sig: frozenset           # numbers, dates, time/number/contrast words, positive symbols (must be identical)
    caps: frozenset          # capitalised words (proper names), casefolded and folded
    first: str               # first token, casefolded
    key: str                 # exact normalised text (casefold, punctuation out, diacritics KEPT): the nonlatin rule
    seq: tuple = ()          # ORDERED stemmed, folded tokens without stop words: the merge identity
    nonlatin: bool = False   # a non-Latin letter, emoji or symbol is present: merge only on exact ``key`` equality


def features(text: str) -> Features:
    t = unicodedata.normalize("NFKC", text or "").replace("’", "'").replace("‘", "'")
    t = re.sub(r"(?i)'s\b", "", t)
    t = re.sub(r"(?i)\b([a-z])'(?=\w)", r"\1 ", t)       # French/Italian elision: n'aime -> n aime
    t = t.replace("'", "")
    nonlatin = any((c.isalpha() and not _is_latin_letter(c)) or unicodedata.category(c) in ("So", "Sk") for c in t)
    raw = [w for w in _TOK.findall(t) if any(ch.isalnum() or ch == "_" for ch in w) or unicodedata.category(w[0]).startswith("S")]
    low = [w.casefold() for w in raw]
    negs = sum(1 for w in low if _fold(w) in _NEG or w in _NEG_SYMBOLS)
    negs += sum(1 for c in t if c in _NEG_CHARS)
    negs += sum(t.count(s) for s in _NEG_JA)
    sig, toks, seq = set(), set(), []
    for w in low:
        f = _fold(w)
        s = _stem(f)
        if w in _NEG_SYMBOLS:
            seq.append(w)
            continue
        if w in _POS_SYMBOLS:
            sig.add(w)
        if f in _NEG or f in _STOP:
            if f in _NEG:
                seq.append(s)          # negation stays IN the ordered sequence: "likes" != "does not like"
            continue
        if any(c.isdigit() for c in w) or f in _VETO_WORDS or s in _VETO_WORDS:
            sig.add(s)
        toks.add(s)
        seq.append(s)
    caps = frozenset(_fold(w.casefold()) for w, lw in zip(raw, low)
                     if w[0].isupper() and _fold(lw) not in _STOP and lw != "i" and not any(c.isdigit() for c in w))
    key = " ".join(low)
    return Features(frozenset(toks), negs, frozenset(sig), caps, _fold(low[0]) if low else "", key, tuple(seq), nonlatin)


def _caps_match(a: Features, b: Features, ta: frozenset, tb: frozenset) -> bool:
    for x in a.caps ^ b.caps:
        owner, other, other_toks = (a, b, tb) if x in a.caps else (b, a, ta)
        # a capital on the FIRST word of one text is ordinary sentence case when the other text has the same word
        if not (x == owner.first and _stem(x) in other_toks | {other.first}):
            return False
    return True


def similar(a: Features, b: Features, cfg: Config, cosine: Callable[[], float | None] | None = None) -> bool:
    """True when two facts say the same thing. Strict by construction: equal ordered token sequences (modulo the filler
    list, punctuation, case, diacritics) and every veto; any non-Latin script, emoji or symbol needs EXACT normalised
    equality. The optional embedding score can only veto, never admit."""
    if not a.seq or not b.seq:
        return False
    if a.nonlatin or b.nonlatin:
        return a.key == b.key and a.negs == b.negs
    if a.seq != b.seq or a.negs != b.negs or a.sig != b.sig or not _caps_match(a, b, a.tokens, b.tokens):
        return False
    if cfg.use_embeddings and cosine is not None:
        c = cosine()
        if c is not None and c < cfg.embed_cosine:
            return False
    return True


# ------------------------------------------------------------------------------------------------------------ helpers
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _parse(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s)
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _sens_union(*vals: str | None) -> str | None:
    cats = {c for v in vals for c in (v or "").split(",") if c}
    return ",".join(sorted(cats)) or None


def _journal(conn: sqlite3.Connection, run_id: str, op: str, fact_id: int, data: dict) -> None:
    conn.execute("INSERT INTO memory_upkeep_journal(run_id, op, fact_id, data) VALUES (?,?,?,?)",
                 (run_id, op, int(fact_id), json.dumps(data, separators=(",", ":"))))


def _begin(conn: sqlite3.Connection) -> None:
    conn.execute("BEGIN IMMEDIATE")


_COLS = ("id, tier, content, importance, source, created_at, last_accessed, last_confirmed, access_count, expires_at, "
         "sensitive, pinned, user_edited, merged_into, merged_from, decay_at")


def _has_upkeep_columns(conn: sqlite3.Connection) -> bool:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(facts)")}
    return all(c in cols for c, _ in _FACT_COLUMNS)


def _vector_lookup(conn: sqlite3.Connection, cfg: Config) -> Callable[[int, int], float | None] | None:
    if not cfg.use_embeddings:
        return None
    try:
        from hub.semantic import embed, store
        emb = embed.get_embedder(load=False)
        if emb is None:
            return None
        cache: dict[int, list[float] | None] = {}

        def vec(i: int):
            if i not in cache:
                row = conn.execute("SELECT vec FROM sem_vectors WHERE kind='fact' AND ref_id=? AND model=? AND dim=?",
                                   (i, emb.model_id, emb.dim)).fetchone()
                cache[i] = store.decode(row[0]) if row else None
            return cache[i]

        def cos(a: int, b: int) -> float | None:
            va, vb = vec(a), vec(b)
            if va is None or vb is None:
                return None
            return sum(x * y for x, y in zip(va, vb))
        return cos
    except Exception as e:  # noqa: BLE001 - the optional layer must never break upkeep
        log.debug("upkeep embeddings skipped: %s", type(e).__name__)
        return None


# ------------------------------------------------------------------------------------------------------ the run
def _eligible(conn: sqlite3.Connection, cfg: Config, now: datetime, newer_cutoff: str,
              stop: Callable[[], bool] | None = None, yield_s: float = 0.0) -> list[dict]:
    """Candidate rows, read in chunks so a huge table neither blocks the GIL for long nor ignores a cancel."""
    cur = conn.execute(
        f"SELECT {_COLS} FROM facts WHERE tier != 'archive' AND pinned = 0 AND user_edited = 0 AND merged_into IS NULL "
        "AND created_at <= ? AND (expires_at IS NULL OR expires_at > ?) ORDER BY id", (newer_cutoff, _iso(now)))
    out: list[dict] = []
    while True:
        chunk = cur.fetchmany(SCAN_CHUNK)
        if not chunk:
            break
        out.extend(dict(r) for r in chunk)
        if stop is not None and stop():
            break
        if yield_s:
            time.sleep(yield_s)
    return out


EXPIRY_TOLERANCE_S = 86400.0     # F4: two expiring facts merge only when their expiries are within a day of each other
SCAN_CHUNK = 2000                # F10: rows read / hashed per slice, with a cancel check and a yield between slices
RECONFIRM_SLACK_S = 86400.0


def _src(r: dict) -> str:
    return r["source"] or "legacy"


def _order(r: dict) -> tuple:
    return (r["created_at"] or "", int(r["id"]))


def _expiry_compatible(a: dict, b: dict) -> bool:
    ea, eb = a["expires_at"], b["expires_at"]
    if (ea is None) != (eb is None):
        return False
    if ea is None:
        return True
    da, db = _parse(ea), _parse(eb)
    return da is not None and db is not None and abs((da - db).total_seconds()) <= EXPIRY_TOLERANCE_S


def _reconfirm_span(r: dict) -> float:
    """Seconds between creation and the last (re-)confirmation: a fact the owner restated later has a long span."""
    lc, ca = _parse(r["last_confirmed"]), _parse(r["created_at"])
    return max(0.0, (lc - ca).total_seconds()) if lc and ca else 0.0


def _confirmed_more(member: dict, keeper: dict) -> bool:
    """True when archiving ``member`` would archive the more confirmed fact (F3): refuse the merge, leave both visible."""
    return (int(member["access_count"] or 0) > int(keeper["access_count"] or 0)
            or _reconfirm_span(member) > _reconfirm_span(keeper) + RECONFIRM_SLACK_S)


def find_clusters(rows: list[dict], cfg: Config, cos: Callable[[int, int], float | None] | None = None, *,
                  stop: Callable[[], bool] | None = None, conflicts: list | None = None,
                  yield_s: float = 0.0) -> list[list[dict]]:
    """Groups ``[keeper, member, ...]``. The KEEPER is always the OLDEST fact (never the newer, never the longer text);
    every member has an identical ordered token sequence (see ``similar``), the same tier, source class and expiry scope
    (within a day) and is not more confirmed than the keeper. Pairs that read as duplicates but differ in provenance or
    confirmation are appended to ``conflicts`` as ``(a_id, b_id, reason)`` and are never merged. No transitive chaining.
    ``stop`` is polled every slice, so a cancel interrupts a large scan."""
    feats: dict[int, Features] = {}
    groups: dict[tuple, list[dict]] = {}
    for n, r in enumerate(rows):
        if n % SCAN_CHUNK == 0 and n:
            if stop is not None and stop():
                return []
            if yield_s:
                time.sleep(yield_s)
        f = features(r["content"])
        feats[r["id"]] = f
        if f.seq:
            groups.setdefault(f.seq, []).append(r)
    clusters: list[list[dict]] = []
    for n, grp in enumerate(groups.values()):
        if len(grp) < 2:
            continue
        if n % 200 == 0 and stop is not None and stop():
            return []
        grp = sorted(grp, key=_order)[:cfg.cluster_posting_cap]       # a huge identical group: oldest slice only
        used: set[int] = set()
        for ix, a in enumerate(grp):
            if a["id"] in used:
                continue
            members: list[dict] = []
            for b in grp[ix + 1:]:
                if b["id"] in used or a["tier"] != b["tier"] or not _expiry_compatible(a, b):
                    continue
                i, j = a["id"], b["id"]
                if not similar(feats[i], feats[j], cfg, (lambda i=i, j=j: cos(i, j)) if cos else None):
                    continue
                reason = "provenance" if _src(a) != _src(b) else ("confirmation" if _confirmed_more(b, a) else None)
                if reason:
                    if conflicts is not None:
                        conflicts.append((i, j, reason))
                    continue
                members.append(b)
            if members:
                used.add(a["id"])
                used.update(m["id"] for m in members)
                clusters.append([a] + members)
    return clusters


_SAME = ("tier", "content", "source", "expires_at", "created_at", "access_count")


def _apply_cluster(conn: sqlite3.Connection, run_id: str, cluster: list[dict], budget: int, now: datetime) -> int:
    """Merge one cluster in ONE short transaction. Returns members archived (0 when a row changed under us). Everything
    the scan decided on (text, tier, source, expiry, age, use count) is re-read and must be unchanged."""
    keeper, members = cluster[0], cluster[1:budget + 1]
    ids = [keeper["id"]] + [m["id"] for m in members]
    _begin(conn)
    try:
        cur = {r["id"]: dict(r) for r in conn.execute(
            f"SELECT {_COLS} FROM facts WHERE id IN ({','.join('?' * len(ids))})", ids)}
        want = {r["id"]: r for r in cluster}
        ok = len(cur) == len(ids) and all(
            cur[i]["tier"] != "archive" and all(cur[i][c] == want[i][c] for c in _SAME)
            and not cur[i]["pinned"] and not cur[i]["user_edited"] and cur[i]["merged_into"] is None for i in ids)
        ok = ok and all(_order(cur[ids[0]]) <= _order(cur[i]) for i in ids[1:])       # the keeper is still the oldest
        if ok:
            ok = all(features(cur[i]["content"]).seq == features(cur[ids[0]]["content"]).seq for i in ids[1:])
        if not ok:
            conn.execute("ROLLBACK")
            return 0
        k = cur[keeper["id"]]
        imp = max(float(cur[i]["importance"]) for i in ids)
        acc = sum(int(cur[i]["access_count"] or 0) for i in ids)
        sens = _sens_union(*(cur[i]["sensitive"] for i in ids))
        exps = [cur[i]["expires_at"] for i in ids if cur[i]["expires_at"]]
        new_exp = max(exps) if exps else None                 # F4: never shorter than the keeper's own (all within a day)
        mf = (k["merged_from"] or ",")
        for m in members:
            mf += f"{m['id']},"
        new = {"imp": imp, "ac": acc, "mf": mf, "exp": new_exp, "lc": k["last_confirmed"]}
        _journal(conn, run_id, "merge_keeper", k["id"], {
            "prev": {"imp": float(k["importance"]), "ac": int(k["access_count"] or 0), "mf": k["merged_from"],
                     "sens": k["sensitive"], "exp": k["expires_at"], "lc": k["last_confirmed"]}, "new": new})
        conn.execute("UPDATE facts SET importance=?, access_count=?, merged_from=?, sensitive=?, expires_at=? WHERE id=?",
                     (imp, acc, mf, sens, new_exp, k["id"]))
        for m in members:
            c = cur[m["id"]]
            _journal(conn, run_id, "merge_member", m["id"],
                     {"keeper": k["id"], "prev_tier": c["tier"], "prev_imp": float(c["importance"])})
            conn.execute("UPDATE facts SET tier='archive', merged_into=?, archived_by=? WHERE id=?",
                         (k["id"], run_id, m["id"]))
        conn.execute("COMMIT")
        return len(members)
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def _archive_pass(conn: sqlite3.Connection, run_id: str, cfg: Config, now: datetime, budget: int,
                  apply: bool, stop: Callable[[], bool], sleep: float) -> list[int]:
    age_cut = _iso(now - timedelta(days=cfg.min_age_days))
    unused_cut = _iso(now - timedelta(days=cfg.archive_unused_days))
    rows = conn.execute(
        "SELECT id, tier, importance, expires_at FROM facts WHERE tier = 'relevant' AND pinned = 0 AND user_edited = 0 "
        "AND merged_into IS NULL AND importance <= ? AND created_at <= ? AND COALESCE(last_accessed, created_at) <= ? "
        "AND created_at <= ? ORDER BY importance, id LIMIT ?",
        (cfg.archive_threshold, age_cut, unused_cut, _iso(now - timedelta(days=cfg.archive_unused_days)), budget)).fetchall()
    done: list[int] = []
    if not apply:
        return [r["id"] for r in rows]
    for r in rows:
        if stop():
            break
        _begin(conn)
        try:
            cur = conn.execute("UPDATE facts SET tier='archive', archived_by=? WHERE id=? AND tier='relevant' AND pinned=0 "
                               "AND user_edited=0 AND importance=?", (run_id, r["id"], r["importance"]))
            if cur.rowcount:
                _journal(conn, run_id, "archive", r["id"], {"prev_tier": "relevant", "imp": float(r["importance"])})
                done.append(r["id"])
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        if sleep:
            time.sleep(sleep)
    return done


def decayed_importance(imp: float, source: str | None, last_use: datetime, decay_at: datetime | None, now: datetime,
                       cfg: Config) -> float:
    """The importance after decay: half-life since max(last_use + grace, previous decay), never under the source's floor,
    never raised. Pure function (the decay-curve tests drive it directly)."""
    floor = cfg.floor_user if source in USER_SOURCES else cfg.floor_inferred
    start = last_use + timedelta(days=cfg.decay_grace_days)
    if decay_at and decay_at > start:
        start = decay_at
    days = (now - start).total_seconds() / 86400.0
    if days <= 0 or imp <= floor:
        return imp
    return max(floor, imp * math.pow(0.5, days / cfg.half_life_days))


def _decay_pass(conn: sqlite3.Connection, run_id: str, cfg: Config, now: datetime, apply: bool,
                stop: Callable[[], bool], sleep: float) -> list[int]:
    cut = _iso(now - timedelta(days=cfg.decay_grace_days))
    age_cut = _iso(now - timedelta(days=cfg.min_age_days))
    rows = conn.execute(
        "SELECT id, importance, source, created_at, last_accessed, last_confirmed, decay_at FROM facts "
        "WHERE tier != 'archive' AND pinned = 0 AND user_edited = 0 AND merged_into IS NULL AND created_at <= ? "
        "AND COALESCE(last_accessed, created_at) <= ? ORDER BY COALESCE(decay_at, '') , id LIMIT ?",
        (age_cut, cut, cfg.max_decays * 4)).fetchall()
    todo: list[tuple[int, float, float, str | None]] = []
    for r in rows:
        last = max([d for d in (_parse(r["last_accessed"]), _parse(r["created_at"]), _parse(r["last_confirmed"])) if d])
        new = decayed_importance(float(r["importance"]), r["source"], last, _parse(r["decay_at"]), now, cfg)
        if float(r["importance"]) - new >= 0.005:
            todo.append((r["id"], float(r["importance"]), round(new, 4), r["decay_at"]))
        if len(todo) >= cfg.max_decays:
            break
    if not apply:
        return [t[0] for t in todo]
    done: list[int] = []
    for n in range(0, len(todo), 25):
        if stop():
            break
        _begin(conn)
        try:
            for fid, old, new, prev_at in todo[n:n + 25]:
                cur = conn.execute("UPDATE facts SET importance=?, decay_at=? WHERE id=? AND importance=? AND pinned=0 "
                                   "AND user_edited=0 AND tier != 'archive'", (new, _iso(now), fid, old))
                if cur.rowcount:
                    _journal(conn, run_id, "decay", fid, {"old": old, "new": new, "prev_at": prev_at})
                    done.append(fid)
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        if sleep:
            time.sleep(sleep)
    return done


def mark_stale_runs(conn: sqlite3.Connection, now: datetime | None = None) -> int:
    """Runs left 'running' by a killed process become 'interrupted' (their journal rows stay valid for undo)."""
    cut = _iso((now or _now()) - timedelta(seconds=STALE_RUN_S))
    return conn.execute("UPDATE memory_upkeep_runs SET state='interrupted', finished_at=? WHERE state='running' "
                        "AND started_at < ?", (_iso(now or _now()), cut)).rowcount


def _acquire(conn: sqlite3.Connection, token: str) -> bool:
    """F10: one applying run per database. A lock row older than STALE_RUN_S is a crashed run and is taken over."""
    _begin(conn)
    try:
        row = conn.execute("SELECT started_at FROM memory_upkeep_lock WHERE id = 1").fetchone()
        started = _parse(row[0]) if row else None
        if started is not None and (_now() - started).total_seconds() < STALE_RUN_S:
            conn.execute("ROLLBACK")
            return False
        conn.execute("INSERT OR REPLACE INTO memory_upkeep_lock(id, run_id, started_at) VALUES (1, ?, ?)",
                     (token, _iso(_now())))
        conn.execute("COMMIT")
        return True
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def _release(conn: sqlite3.Connection, token: str) -> None:
    try:
        conn.execute("DELETE FROM memory_upkeep_lock WHERE run_id = ?", (token,))
    except sqlite3.Error as e:
        log.warning("memory upkeep lock release failed (%s)", type(e).__name__)


def run_once(conn: sqlite3.Connection, *, apply: bool = False, cfg: Config | None = None, now: datetime | None = None,
             stop: threading.Event | None = None, idle: Callable[[], bool] | None = None, record: bool = True,
             sleep: float = THROTTLE_S, budget_s: float = RUN_BUDGET_S, emit: bool = True) -> dict:
    """One bounded pass: merge, then archive, then decay. ``apply=False`` only reports (ids and counts, no text).
    ``conn`` needs ``isolation_level=None`` for the apply path (explicit short transactions). At most one applying run
    per database: a second caller gets ``state='busy'`` and changes nothing."""
    if not apply:
        return _run_once(conn, apply=False, cfg=cfg, now=now, stop=stop, idle=idle, record=record, sleep=sleep,
                         budget_s=budget_s, emit=emit)
    if not _has_upkeep_columns(conn):
        raise RuntimeError("memory upkeep schema is not initialised (run init_db first)")
    token = uuid.uuid4().hex
    if not _acquire(conn, token):
        return {"run_id": None, "dry_run": False, "scanned": 0, "merged": [], "archived": [], "decayed": [],
                "conflicts": [], "state": "busy"}
    try:
        return _run_once(conn, apply=True, cfg=cfg, now=now, stop=stop, idle=idle, record=record, sleep=sleep,
                         budget_s=budget_s, emit=emit)
    finally:
        _release(conn, token)


def _run_once(conn: sqlite3.Connection, *, apply: bool, cfg: Config | None, now: datetime | None,
              stop: threading.Event | None, idle: Callable[[], bool] | None, record: bool, sleep: float,
              budget_s: float, emit: bool) -> dict:
    cfg = cfg or config()
    now = now or _now()
    run_id = uuid.uuid4().hex[:12]
    deadline = time.monotonic() + budget_s

    def should_stop() -> bool:
        return bool((stop is not None and stop.is_set()) or time.monotonic() > deadline or (idle is not None and not idle()))

    result: dict[str, Any] = {"run_id": run_id, "dry_run": not apply, "scanned": 0, "merged": [], "archived": [],
                              "decayed": [], "conflicts": [], "state": "done"}
    if not _has_upkeep_columns(conn):
        if apply or record:
            raise RuntimeError("memory upkeep schema is not initialised (run init_db first)")
        result["state"] = "skipped_no_schema"
        return result
    recording = record and apply
    if recording:
        mark_stale_runs(conn, now)
        _prune_journal(conn)
        conn.execute("INSERT INTO memory_upkeep_runs(run_id, started_at, mode, state) VALUES (?,?,?, 'running')",
                     (run_id, _iso(now), "apply"))
    try:
        cap = max(0, int(cfg.max_changes))
        yield_s = min(float(sleep), 0.002)
        rows = _eligible(conn, cfg, now, _iso(now - timedelta(days=cfg.min_age_days)), should_stop, yield_s)
        result["scanned"] = len(rows)
        cos = _vector_lookup(conn, cfg)
        found: list[tuple] = []
        clusters = [] if should_stop() else find_clusters(rows, cfg, cos, stop=should_stop, conflicts=found,
                                                          yield_s=yield_s)
        result["conflicts"] = [list(c) for c in found]
        if recording and found:
            _record_conflicts(conn, run_id, found)
        for cluster in clusters:
            if cap <= 0 or should_stop():
                break
            take = min(len(cluster) - 1, cap)
            if apply:
                n = _apply_cluster(conn, run_id, cluster, cap, now)
                if n:
                    result["merged"].extend(m["id"] for m in cluster[1:n + 1])
                    cap -= n
                if sleep:
                    time.sleep(sleep)
            else:
                result["merged"].extend(m["id"] for m in cluster[1:take + 1])
                cap -= take
        if cap > 0 and not should_stop():
            arch = _archive_pass(conn, run_id, cfg, now, cap, apply, should_stop, sleep)
            result["archived"] = arch
        if not should_stop():
            result["decayed"] = _decay_pass(conn, run_id, cfg, now, apply, should_stop, sleep)
        if should_stop():
            result["state"] = "cancelled" if (stop is not None and stop.is_set()) else "partial"
    except Exception as e:  # noqa: BLE001 - recorded by type only; the changes already committed stay consistent
        result["state"] = "error"
        result["error"] = type(e).__name__
        log.warning("memory upkeep run %s failed (%s)", run_id, type(e).__name__)
    if recording:
        conn.execute("UPDATE memory_upkeep_runs SET finished_at=?, state=?, scanned=?, merged=?, archived=?, decayed=?, "
                     "error=? WHERE run_id=?",
                     (_iso(_now()), result["state"], result["scanned"], len(result["merged"]), len(result["archived"]),
                      len(result["decayed"]), result.get("error"), run_id))
    log.info("memory upkeep run=%s apply=%s scanned=%d merged=%d archived=%d decayed=%d state=%s", run_id, apply,
             result["scanned"], len(result["merged"]), len(result["archived"]), len(result["decayed"]), result["state"])
    if emit:
        _emit(result)
    return result


def _emit(result: dict) -> None:
    """One activity row: counts and the run id only, never fact text."""
    try:
        from hub import events
        events.emit_activity("memory_upkeep", "Memory upkeep", persist=bool(not result["dry_run"]),
                             detail=f"merged {len(result['merged'])}, archived {len(result['archived'])}, "
                                    f"decayed {len(result['decayed'])}",
                             data={"run_id": result["run_id"], "dry_run": result["dry_run"], "state": result["state"],
                                   "merged": len(result["merged"]), "archived": len(result["archived"]),
                                   "decayed": len(result["decayed"])})
    except Exception as e:  # noqa: BLE001 - observability only
        log.debug("upkeep activity skipped: %s", type(e).__name__)


def _prune_journal(conn: sqlite3.Connection) -> None:
    """F7: journal rows of runs older than the retention window are dropped (the runs' counts stay)."""
    cut = _iso(_now() - timedelta(days=JOURNAL_RETENTION_DAYS))
    conn.execute("DELETE FROM memory_upkeep_journal WHERE run_id IN "
                 "(SELECT run_id FROM memory_upkeep_runs WHERE started_at < ?)", (cut,))


def _record_conflicts(conn: sqlite3.Connection, run_id: str, found: list[tuple]) -> None:
    """Persist merge-refused pairs (ids and a reason code only) so the owner can see them in status."""
    for a, b, reason in found[:500]:
        conn.execute("INSERT OR REPLACE INTO memory_upkeep_conflicts(a, b, reason, run_id) VALUES (?,?,?,?)",
                     (min(a, b), max(a, b), reason, run_id))


# ------------------------------------------------------------------------------------------------------------ undo
def undo(conn: sqlite3.Connection, run_id: str) -> dict:
    """Reverse one run, newest change first, one short transaction per journal row. A fact that changed since (edited,
    pinned, deleted, re-decayed) is left alone and counted as skipped. ``sensitive`` flags are never loosened. A second
    undo of the same run reports ``already_undone``. Members of a merge whose keeper the owner has edited stay archived
    (``keeper_edited`` counts them). A deleted / forgotten fact is never brought back."""
    run = conn.execute("SELECT state FROM memory_upkeep_runs WHERE run_id=?", (run_id,)).fetchone()
    if run is None:
        raise KeyError(run_id)
    if run["state"] == "undone":
        return {"restored": 0, "skipped": 0, "keeper_edited": 0, "already_undone": True}
    counts = {"restored": 0, "skipped": 0, "keeper_edited": 0, "already_undone": False}
    rows = conn.execute("SELECT id, op, fact_id, data FROM memory_upkeep_journal WHERE run_id=? AND undone=0 "
                        "ORDER BY id DESC", (run_id,)).fetchall()
    for jr in rows:
        d = json.loads(jr["data"])
        fid = int(jr["fact_id"])
        _begin(conn)
        try:
            ok = _undo_row(conn, run_id, jr["op"], fid, d, counts)
            conn.execute("UPDATE memory_upkeep_journal SET undone=1 WHERE id=?", (jr["id"],))
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        counts["restored" if ok else "skipped"] += 1
    conn.execute("UPDATE memory_upkeep_runs SET state='undone' WHERE run_id=?", (run_id,))
    return counts


def _undo_row(conn: sqlite3.Connection, run_id: str, op: str, fid: int, d: dict, counts: dict | None = None) -> bool:
    if op == "merge_member":
        kp = conn.execute("SELECT user_edited FROM facts WHERE id=?", (d["keeper"],)).fetchone()
        if kp is None or kp["user_edited"]:       # keeper gone or edited by the owner: the member stays archived
            if kp is not None and counts is not None:
                counts["keeper_edited"] += 1
            return False
        cur = conn.execute("UPDATE facts SET tier=?, merged_into=NULL, archived_by=NULL WHERE id=? AND archived_by=? "
                           "AND tier='archive' AND user_edited=0", (d["prev_tier"], fid, run_id))
        if cur.rowcount:
            conn.execute("UPDATE facts SET merged_from = replace(merged_from, ',' || ? || ',', ',') WHERE id=?",
                         (fid, d["keeper"]))
        return bool(cur.rowcount)
    if op == "merge_keeper":
        p, n = d["prev"], d["new"]
        cur = conn.execute("SELECT importance, access_count, expires_at, last_confirmed FROM facts WHERE id=?",
                           (fid,)).fetchone()
        if cur is None:
            return False
        sets, args = [], []
        if abs(float(cur["importance"]) - n["imp"]) < 1e-9:
            sets.append("importance=?"); args.append(p["imp"])
        if int(cur["access_count"] or 0) == n["ac"]:
            sets.append("access_count=?"); args.append(p["ac"])
        if cur["expires_at"] == n.get("exp", cur["expires_at"]):      # F4/F8: exact scalar snapshot, only if unchanged since
            sets.append("expires_at=?"); args.append(p.get("exp"))
        if cur["last_confirmed"] == n.get("lc", cur["last_confirmed"]):
            sets.append("last_confirmed=?"); args.append(p.get("lc"))
        if not sets:
            return False
        conn.execute(f"UPDATE facts SET {', '.join(sets)} WHERE id=?", (*args, fid))
        return True
    if op == "archive":
        cur = conn.execute("UPDATE facts SET tier=?, archived_by=NULL WHERE id=? AND archived_by=? AND tier='archive' "
                           "AND user_edited=0", (d["prev_tier"], fid, run_id))
        return bool(cur.rowcount)
    if op == "decay":
        cur = conn.execute("UPDATE facts SET importance=?, decay_at=? WHERE id=? AND ABS(importance - ?) < 0.00001 "
                           "AND user_edited=0", (d["old"], d["prev_at"], fid, d["new"]))
        return bool(cur.rowcount)
    return False


# --------------------------------------------------------------------------------------------------- status / loop
def status(conn: sqlite3.Connection | None = None) -> dict:
    """Counts only (never fact text): setting state, archive/merge totals, the last runs."""
    from hub import memory
    own = conn is None
    conn = conn or memory._connect()
    try:
        if not _has_upkeep_columns(conn):
            return {"enabled": enabled(), "dry_run": dry_run_setting(), "schema": False}
        one = lambda sql: int(conn.execute(sql).fetchone()[0])  # noqa: E731
        runs = [dict(r) for r in conn.execute(
            "SELECT run_id, started_at, finished_at, mode, state, scanned, merged, archived, decayed, error "
            "FROM memory_upkeep_runs ORDER BY started_at DESC LIMIT 5")]
        return {"enabled": enabled(), "dry_run": dry_run_setting(), "schema": True,
                "facts_total": one("SELECT COUNT(*) FROM facts"),
                "archived_by_upkeep": one("SELECT COUNT(*) FROM facts WHERE archived_by IS NOT NULL AND merged_into IS NULL"),
                "merged_away": one("SELECT COUNT(*) FROM facts WHERE merged_into IS NOT NULL"),
                "pinned": one("SELECT COUNT(*) FROM facts WHERE pinned = 1"), "recent_runs": runs,
                "conflicts": one("SELECT COUNT(*) FROM memory_upkeep_conflicts"),
                "conflict_pairs": [dict(r) for r in conn.execute(
                    "SELECT a, b, reason FROM memory_upkeep_conflicts ORDER BY a, b LIMIT 50")]}
    finally:
        if own:
            conn.close()


def _last_finished(conn: sqlite3.Connection) -> datetime | None:
    row = conn.execute("SELECT MAX(started_at) FROM memory_upkeep_runs").fetchone()
    return _parse(row[0]) if row else None


USER_QUIET_S = 60.0               # F10: no user turn in the last minute before (and while) a run


def user_recently_active(window_s: float = USER_QUIET_S, now: datetime | None = None) -> bool:
    """True when the owner sent a message in the last ``window_s`` seconds. Unknown (unreadable DB) counts as active."""
    try:
        from hub import memory
        conn = memory._connect()
        try:
            row = conn.execute("SELECT MAX(created_at) FROM turns WHERE role = 'user'").fetchone()
        finally:
            conn.close()
        last = _parse(row[0]) if row else None
        return last is not None and ((now or _now()) - last).total_seconds() < window_s
    except Exception:  # noqa: BLE001 - cannot tell: do not run
        return True


class Upkeeper:
    """Daemon thread: wakes every POLL_S, runs at most once per INTERVAL_S, only when enabled, no agent call is in flight
    and the owner has not sent a message in the last minute."""

    def __init__(self, idle_fn: Callable[[], bool] | None = None, interval_s: float = INTERVAL_S) -> None:
        if idle_fn is None:
            from hub.semantic.backfill import default_idle
            idle_fn = default_idle
        base_idle = idle_fn
        cache = {"t": 0.0, "v": True}

        def _idle() -> bool:        # agent idle AND no recent user turn (the user check is cached for a few seconds)
            if not base_idle():
                return False
            t = time.monotonic()
            if t - cache["t"] > 5.0:
                cache["v"] = not user_recently_active()
                cache["t"] = t
            return cache["v"]
        self._idle = _idle
        self.interval_s = interval_s
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None
        self.last: dict | None = None
        self.failures = 0

    def step(self) -> float:
        if not enabled():
            return POLL_S
        if not self._idle():
            return POLL_S
        from hub import memory
        conn = memory._connect()
        try:
            conn.isolation_level = None
            last = _last_finished(conn)
            if last is not None and (_now() - last).total_seconds() < self.interval_s:
                return POLL_S
            res = run_once(conn, apply=not dry_run_setting(), stop=self.stop, idle=self._idle,
                           record=not dry_run_setting())
            if res["dry_run"]:      # a report-only run is not journaled; remember it in memory so we do not spin
                self.last = res
                conn.execute("INSERT OR IGNORE INTO memory_upkeep_runs(run_id, started_at, finished_at, mode, state, scanned,"
                             " merged, archived, decayed) VALUES (?,?,?,?,?,?,?,?,?)",
                             (res["run_id"], _iso(_now()), _iso(_now()), "dry_run", res["state"], res["scanned"],
                              len(res["merged"]), len(res["archived"]), len(res["decayed"])))
            self.last = res
        finally:
            conn.close()
        return POLL_S

    def _loop(self) -> None:
        while not self.stop.is_set():
            try:
                wait = self.step()
                self.failures = 0
            except Exception as e:  # noqa: BLE001 - keep the thread alive, back off
                self.failures += 1
                wait = min(600.0, POLL_S * 2 ** min(self.failures, 4))
                log.warning("memory upkeep tick failed (%s)", type(e).__name__)
            self.stop.wait(timeout=wait)

    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        self.stop.clear()
        self.thread = threading.Thread(target=self._loop, name="iris-memory-upkeep", daemon=True)
        self.thread.start()

    def cancel(self, join_s: float = 2.0) -> None:
        self.stop.set()
        if self.thread:
            self.thread.join(join_s)


_lock = threading.Lock()
_upkeeper: Upkeeper | None = None


def ensure_started() -> bool:
    """Start the background thread once (idempotent). It idles until the setting is switched on."""
    global _upkeeper
    with _lock:
        if _upkeeper is None:
            _upkeeper = Upkeeper()
        _upkeeper.start()
    return True


def stop_background() -> None:
    global _upkeeper
    with _lock:
        u, _upkeeper = _upkeeper, None
    if u is not None:
        u.cancel()
