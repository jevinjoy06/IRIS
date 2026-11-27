"""Hybrid ranking for ME-01: keyword list + cosine list fused by reciprocal rank, then a small importance / recency nudge.

The ranking is pure arithmetic over ids, ranks and numbers. Fact / procedure TEXT is only ever fed to the embedder (which
turns it into numbers) and is never parsed for instructions, so injection text in a fact cannot change the ranking logic.
Nothing here logs memory text, only counts and ids.

Fusion:  score(id) = sum over lists of  weight / (RRF_K + rank)   (rank starts at 1; missing from a list = no term)
Nudge:   score * (1 + IMPORTANCE_WEIGHT * (importance - 0.5) + RECENCY_WEIGHT * 0.5 ** (age_days / RECENCY_HALF_LIFE_DAYS))
Budget:  a HARD wall-clock deadline of ``QUERY_BUDGET_S`` covers embedding the query (run in a worker thread that the turn
         stops waiting for at the deadline) and the chunked cosine scan. Past it the turn gets the keyword result (``None``) and
         semantic search is paused for ``COOLDOWN_S``. If a backfill batch holds the model (``embed.Busy``) the turn falls back at
         once without pausing.
Vector-only hits (no keyword match) are the new way for text to reach a prompt, so they are limited: at most
         ``VECTOR_ONLY_MAX`` per call and only above ``min_cosine + VECTOR_ONLY_MARGIN``. They then flow through the same
         callers as keyword hits, so they get exactly the same private / untrusted fencing and filters.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from typing import Mapping, Sequence

from hub.semantic import embed, store

log = logging.getLogger("iris.semantic")

RRF_K = 60
W_KEYWORD = 1.0
W_VECTOR = 1.0
IMPORTANCE_WEIGHT = 0.15
RECENCY_WEIGHT = 0.10
RECENCY_HALF_LIFE_DAYS = 60.0
VECTOR_K = 20                   # cosine list length fed to fusion
QUERY_BUDGET_S = 0.25           # wall clock for embed(query) + cosine scoring
BUSY_WAIT_S = 0.05             # how long a turn waits for a model a backfill chunk is using before going keyword-only
COOLDOWN_S = 300.0              # semantic search pause after a budget overrun
MAX_QUERY_CHARS = 500
VECTOR_ONLY_MAX = 3             # most hits per call that have no keyword evidence at all
VECTOR_ONLY_MARGIN = 0.05       # ... and they must beat the model's min_cosine by this much

_cache: "OrderedDict[tuple[str, str], list[float]]" = OrderedDict()
_cache_lock = threading.Lock()
_disabled_until = 0.0
_last_error = ""


def rrf(rank_lists: Sequence[Sequence[int]], weights: Sequence[float] | None = None, k: int = RRF_K) -> dict[int, float]:
    """Reciprocal rank fusion. Duplicates within one list count once (first position)."""
    weights = list(weights) if weights is not None else [1.0] * len(rank_lists)
    out: dict[int, float] = {}
    for lst, w in zip(rank_lists, weights):
        seen: set[int] = set()
        rank = 0
        for item in lst:
            if item in seen:
                continue
            seen.add(item)
            rank += 1
            out[item] = out.get(item, 0.0) + w / (k + rank)
    return out


def nudge(score: float, importance: float, age_days: float) -> float:
    imp = max(0.0, min(1.0, float(importance)))
    return score * (1.0 + IMPORTANCE_WEIGHT * (imp - 0.5)
                    + RECENCY_WEIGHT * 0.5 ** (max(0.0, float(age_days)) / RECENCY_HALF_LIFE_DAYS))


def enabled() -> bool:
    """The ``semantic_memory_enabled`` setting (default False). Any failure reading it means off."""
    try:
        from hub import settings
        return bool(settings.get("semantic_memory_enabled"))
    except Exception:  # noqa: BLE001 - a settings problem must never break recall
        return False


class _Overrun(Exception):
    """Embedding the query did not finish inside the budget."""


def _query_vector(emb: embed.Embedder, text: str, budget_s: float) -> list[float]:
    """Embed ``text`` but never block the caller past ``budget_s``: the work runs in a daemon thread and the turn stops
    waiting at the deadline (``_Overrun``). Models that offer ``embed_query`` also stop waiting for a busy session."""
    key = (emb.model_id, text)
    with _cache_lock:
        hit = _cache.get(key)
        if hit is not None:
            _cache.move_to_end(key)
            return hit
    box: dict = {}

    def work() -> None:
        try:
            fn = getattr(emb, "embed_query", None)
            box["v"] = (fn([text], min(BUSY_WAIT_S, budget_s)) if fn is not None else emb.embed([text]))[0]
        except BaseException as e:  # noqa: BLE001 - handed back to the caller below
            box["e"] = e

    t = threading.Thread(target=work, name="iris-semantic-query", daemon=True)
    t.start()
    t.join(max(0.0, budget_s))
    if t.is_alive():
        raise _Overrun()
    if "e" in box:
        raise box["e"]
    vec = box["v"]
    with _cache_lock:
        _cache[key] = vec
        while len(_cache) > 64:
            _cache.popitem(last=False)
    return vec


def reset_state() -> None:
    global _disabled_until, _last_error
    _disabled_until, _last_error = 0.0, ""
    with _cache_lock:
        _cache.clear()


def paused() -> bool:
    return time.monotonic() < _disabled_until


def last_error() -> str:
    return _last_error


def vector_hits(kind: str, query: str, now_iso: str = "") -> list[tuple[int, float]] | None:
    """Cosine top-K ids for ``query`` or None when semantic search is off / unavailable / over budget (keyword only)."""
    global _disabled_until, _last_error
    if not enabled() or paused():
        return None
    emb = embed.get_embedder(load=False)       # never loads a model on the turn path
    if emb is None:
        from hub.semantic import backfill
        backfill.ensure_started()              # loads the model (or records why not) off the turn path
        return None
    text = " ".join(str(query).split())[:MAX_QUERY_CHARS]
    if not text:
        return None
    t0 = time.monotonic()
    deadline = t0 + QUERY_BUDGET_S
    try:
        qv = _query_vector(emb, text, QUERY_BUDGET_S)
        from hub import memory
        with memory._connect() as conn:
            store.ensure_schema(conn)
            hits = store.topk(conn, kind, qv, emb.model_id, limit=VECTOR_K, min_cosine=emb.min_cosine,
                              now_iso=now_iso, deadline=deadline)
    except embed.Busy:
        _last_error = "embedder busy"          # a backfill batch has the model: keyword only for this turn, no pause
        return None
    except _Overrun:
        return _over_budget()
    except Exception as e:  # noqa: BLE001 - degrade to keyword search, never fail a turn
        _last_error = type(e).__name__
        log.warning("semantic search failed (%s); using keyword search", _last_error)
        return None
    if time.monotonic() > deadline:
        return _over_budget()
    return hits


def _over_budget() -> None:
    global _disabled_until, _last_error
    _disabled_until = time.monotonic() + COOLDOWN_S
    _last_error = "query budget exceeded"
    log.warning("semantic search over its %.2fs budget; paused for %.0fs", QUERY_BUDGET_S, COOLDOWN_S)
    return None


def fuse(kind: str, query: str, keyword_ids: Sequence[int], meta: Mapping[int, tuple[float, float]], limit: int,
         now_iso: str = "") -> list[tuple[int, float]] | None:
    """Ranked ``(id, score)`` from keyword + vector evidence, or None when the semantic path is not available.

    ``meta`` maps every ALLOWED id (already live, quality- and sensitivity-filtered by the caller) to
    ``(importance 0..1, age_days)``; a vector hit outside it is dropped, so semantic search can never resurrect a row the
    keyword path would have excluded."""
    vec = vector_hits(kind, query, now_iso)
    if vec is None:
        return None
    kw_ids = [i for i in keyword_ids if i in meta]
    kw_set = set(kw_ids)
    emb = embed.get_embedder(load=False)
    floor = (emb.min_cosine if emb is not None else 0.0) + VECTOR_ONLY_MARGIN
    vec_ids, only = [], 0
    for i, sim in vec:
        if i not in meta:
            continue
        if i not in kw_set:                     # vector-only: no keyword evidence, so it must clear a higher bar and a cap
            if sim < floor or only >= VECTOR_ONLY_MAX:
                continue
            only += 1
        vec_ids.append(i)
    fused = rrf([kw_ids, vec_ids], [W_KEYWORD, W_VECTOR])
    ranked = sorted(((i, nudge(s, *meta[i])) for i, s in fused.items()), key=lambda x: (-x[1], x[0]))
    return ranked[:limit]
