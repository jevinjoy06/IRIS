"""Citation store: sources, claims and the claim-to-source binding (design 7.6).

A claim cannot exist without at least one stored source, and ``validate_text`` flags any ``[S<n>]`` marker that is
not a stored source and any non-heading line without a marker. The database path is always explicit
(``":memory:"`` or a temp file in tests); there is no default location.
"""
from __future__ import annotations

import re
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_TRACKING = re.compile(r"^(utm_|fbclid$|gclid$|mc_|ref$|ref_src$)", re.I)
MARKER = re.compile(r"\[S(\d+)\]")

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
  id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, url TEXT NOT NULL, domain TEXT NOT NULL,
  tier TEXT NOT NULL, title TEXT, snippet TEXT, retrieved_at TEXT NOT NULL, UNIQUE(job_id, url));
CREATE TABLE IF NOT EXISTS claims (
  id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, text TEXT NOT NULL, confidence REAL NOT NULL);
CREATE TABLE IF NOT EXISTS claim_sources (
  claim_id INTEGER NOT NULL REFERENCES claims(id) ON DELETE CASCADE,
  source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE, PRIMARY KEY (claim_id, source_id));
"""


def canonical_url(url: str) -> str:
    """Drop fragments and tracking parameters so utm variants dedupe."""
    p = urlsplit(url.strip())
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not _TRACKING.match(k)]
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/") or "/", urlencode(q), ""))


@dataclass(frozen=True)
class Source:
    id: int
    job_id: str
    url: str
    domain: str
    tier: str
    title: str
    snippet: str
    retrieved_at: str

    @property
    def marker(self) -> str:
        return f"[S{self.id}]"


@dataclass(frozen=True)
class Claim:
    id: int
    job_id: str
    text: str
    confidence: float
    source_ids: tuple[int, ...]


class CitationError(ValueError):
    pass


def _source(r: sqlite3.Row) -> Source:
    return Source(**{k: r[k] or "" if k in ("title", "snippet") else r[k] for k in Source.__dataclass_fields__})


class CitationStore:
    def __init__(self, path: str) -> None:
        if not path:
            raise ValueError("CitationStore needs an explicit path (':memory:' or a file)")
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(SCHEMA)

    def close(self) -> None:
        self._conn.close()

    def add_source(self, job_id: str, url: str, *, domain: str, tier: str, title: str = "", snippet: str = "") -> Source:
        cu = canonical_url(url)
        now = datetime.now(timezone.utc).isoformat()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO sources (job_id,url,domain,tier,title,snippet,retrieved_at) VALUES (?,?,?,?,?,?,?)",
                (job_id, cu, domain, tier, title[:300], snippet[:600], now))
            row = self._conn.execute("SELECT * FROM sources WHERE job_id=? AND url=?", (job_id, cu)).fetchone()
        return _source(row)

    def sources(self, job_id: str) -> list[Source]:
        return [_source(r) for r in self._conn.execute("SELECT * FROM sources WHERE job_id=? ORDER BY id", (job_id,))]

    def add_claim(self, job_id: str, text: str, source_ids: Sequence[int], confidence: float) -> Claim:
        ids = tuple(dict.fromkeys(int(i) for i in source_ids))
        if not ids or not text.strip():
            raise CitationError("a claim needs text and at least one source")
        have = {r["id"] for r in self._conn.execute("SELECT id FROM sources WHERE job_id=?", (job_id,))}
        if not set(ids) <= have:
            raise CitationError("claim cites a source that is not stored for this job")
        conf = max(0.0, min(1.0, float(confidence)))
        with self._lock, self._conn:
            cur = self._conn.execute("INSERT INTO claims (job_id,text,confidence) VALUES (?,?,?)",
                                     (job_id, text.strip(), conf))
            self._conn.executemany("INSERT INTO claim_sources (claim_id,source_id) VALUES (?,?)",
                                   [(cur.lastrowid, i) for i in ids])
        return Claim(cur.lastrowid, job_id, text.strip(), conf, ids)

    def claims(self, job_id: str) -> list[Claim]:
        out = []
        for r in self._conn.execute("SELECT * FROM claims WHERE job_id=? ORDER BY id", (job_id,)).fetchall():
            ids = tuple(x["source_id"] for x in self._conn.execute(
                "SELECT source_id FROM claim_sources WHERE claim_id=? ORDER BY source_id", (r["id"],)))
            out.append(Claim(r["id"], r["job_id"], r["text"], r["confidence"], ids))
        return out

    def validate_text(self, job_id: str, text: str) -> list[str]:
        """Problems with ``text``: unknown citation ids and uncited non-empty lines. Empty list means clean."""
        have = {s.id for s in self.sources(job_id)}
        problems: list[str] = []
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            ids = [int(m) for m in MARKER.findall(line)]
            if not ids:
                problems.append(f"uncited: {line[:60]}")
            problems += [f"unknown citation S{i}" for i in ids if i not in have]
        return problems

    def render(self, job_id: str, claims: Iterable[Claim] | None = None) -> str:
        cl = list(claims) if claims is not None else self.claims(job_id)
        if not cl:
            return ""
        body = "\n".join(f"- {c.text} " + "".join(f"[S{i}]" for i in c.source_ids) for c in cl)
        refs = "\n".join(f"[S{s.id}] ({s.tier}) {s.title or s.domain} - {s.url}" for s in self.sources(job_id))
        return f"{body}\n\n## Sources\n{refs}"
