"""Watch runner (a runtime COMPONENT): a 30 s tick runs due checks, with budgets, host spacing and backoff.

Never takes the GPU lane and never touches the model budgets: a check is a hash plus a diff. Switches read on every
tick: the autonomy kill switch (no checks), ``IRIS_WATCH=0`` / setting ``watch_enabled`` (off), and local-only /
connectors-off (web+feed paused with ``pause_reason='local_only'``; file+folder still run).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import timedelta
from urllib.parse import urlsplit

from hub import clock as hub_clock
from hub import settings
from hub.watch import checks, normalize, notify, store

log = logging.getLogger("iris.watch")

TICK_S = 30
CONCURRENCY = 2
DAILY_CHECKS = 600
DAILY_BYTES = 100 * 1024 * 1024
HOST_SPACING_S = 300
HOST_PER_HOUR = 12
MAX_BACKOFF_S = 86400
ERROR_AFTER = 5
DUE_BATCH = 10

_host_hits: dict[str, list[float]] = {}


def reset_for_tests() -> None:
    _host_hits.clear()


def enabled() -> bool:
    if os.environ.get("IRIS_WATCH", "").strip().lower() in ("0", "false", "off", "no"):
        return False
    from hub import labs
    if not labs.enabled():            # V1-01: watches are a Labs feature; off => the tick runs nothing
        return False
    try:
        return bool(settings.get("watch_enabled"))
    except KeyError:
        return True                                  # setting not defined: default on
    except Exception:  # noqa: BLE001 - cannot read settings: fail closed
        return False


def _web_blocked() -> bool:
    from hub.connectors import egress
    try:
        return egress.local_only() or not egress.connectors_enabled()
    except Exception:  # noqa: BLE001 - fail closed for the network kinds only
        return True


def _host(w: dict) -> str:
    try:
        return (urlsplit(w["target"]).hostname or "").lower()
    except ValueError:
        return ""


def host_wait(host: str, now_ts: float) -> float:
    """Seconds until ``host`` may be checked again (0 = now): 1 per 5 min and 12 per hour across all watches."""
    hits = [t for t in _host_hits.get(host, []) if now_ts - t < 3600]
    _host_hits[host] = hits
    wait = 0.0
    if hits and now_ts - hits[-1] < HOST_SPACING_S:
        wait = HOST_SPACING_S - (now_ts - hits[-1])
    if len(hits) >= HOST_PER_HOUR:
        wait = max(wait, 3600 - (now_ts - hits[0]))
    return wait


def _daily(conn, day: str) -> dict:
    conn.execute("INSERT OR IGNORE INTO watch_daily (day) VALUES (?)", (day,))
    return dict(conn.execute("SELECT * FROM watch_daily WHERE day=?", (day,)).fetchone())


def next_interval(w: dict, fail_count: int, retry_after: float | None) -> float:
    base = w["interval_s"] * store.jitter(w["id"])
    if fail_count:
        base = min(base * (2 ** fail_count), MAX_BACKOFF_S)
    if retry_after:
        base = max(base, min(retry_after, MAX_BACKOFF_S))
    return base


def _diff_structured(kind: str, old_body: str, res: checks.CheckResult) -> tuple[bool, int, int, str, str, int]:
    """(changed, added, removed, diff, excerpt, new_count) for feed/folder/web/file against the stored snapshot body."""
    if kind == "feed":
        old = json.loads(old_body or "{}")
        old_keys, old_titles = set(old.get("keys", [])), old.get("titles", {})
        new_keys = [k for k in res.keys if k not in old_keys]
        gone = [k for k in old.get("keys", []) if k not in set(res.keys)]
        lines = [f"+{res.titles.get(k, '')}" for k in new_keys] + [f"-{old_titles.get(k, '')}" for k in gone]
        diff = "\n".join(lines[:normalize.MAX_DIFF_LINES])[:normalize.MAX_DIFF_BYTES]
        excerpt = (res.titles.get(new_keys[0], "") if new_keys else (old_titles.get(gone[0], "") if gone else ""))
        return bool(new_keys or gone), len(new_keys), len(gone), diff, excerpt[:normalize.EXCERPT_CHARS], len(new_keys)
    if kind == "folder":
        old = json.loads(old_body or "{}")
        added = sorted(set(res.entries) - set(old))
        removed = sorted(set(old) - set(res.entries))
        modified = sorted(n for n in res.entries if n in old and res.entries[n] != old[n])
        lines = [f"+{n}" for n in added] + [f"-{n}" for n in removed] + [f"~{n}" for n in modified]
        diff = "\n".join(lines[:normalize.MAX_DIFF_LINES])[:normalize.MAX_DIFF_BYTES]
        first = (added or modified or removed or [""])[0]
        return bool(lines), len(added) + len(modified), len(removed), diff, first[:normalize.EXCERPT_CHARS], len(added)
    if kind == "file" and not res.text_diffable:
        return True, 0, 0, "changed (binary / too large to diff)", "changed (binary / too large to diff)", 0
    a, r, diff, ex = normalize.diff_lines(old_body, res.text)
    return True, a, r, diff, ex, 0


def apply_result(w: dict, res: checks.CheckResult, now) -> dict:
    """Fold one CheckResult into the DB (snapshot, change row, schedule) and notify. Returns a small outcome dict."""
    kind = w["kind"]
    out = {"id": w["id"], "ok": res.ok, "changed": False, "notified": False}
    day = store.day_key(now)
    with store.connect() as conn:
        d = _daily(conn, day)
        conn.execute("UPDATE watch_daily SET checks=checks+1, bytes=bytes+? WHERE day=?", (res.nbytes, day))
        if not res.ok:
            fails = w["fail_count"] + 1
            nxt = now + timedelta(seconds=next_interval(w, fails, res.retry_after))
            status = "error" if fails >= ERROR_AFTER else w["status"]
            conn.execute("UPDATE watches SET fail_count=?, last_error=?, last_check_at=?, next_check_at=?, status=? WHERE id=?",
                         (fails, res.error[:200], store.iso(now), store.iso(nxt), status, w["id"]))
            out["error"] = res.error
            out["went_error"] = status == "error" and w["status"] != "error"
        else:
            nxt = store.iso(now + timedelta(seconds=next_interval(w, 0, None)))
            conn.execute("UPDATE watches SET fail_count=0, last_error=NULL, last_check_at=?, last_ok_at=?, next_check_at=?, "
                         "etag=COALESCE(?, etag), last_modified=COALESCE(?, last_modified), pause_reason=NULL WHERE id=?",
                         (store.iso(now), store.iso(now), nxt, res.etag, res.last_modified, w["id"]))
            if not res.not_modified:
                _fold(conn, w, res, now, out)
    if out.get("went_error"):
        notify.notify_state("error", w)
    if out.get("pending_notify"):
        added, removed, number = out.pop("pending_notify")
        notify.notify_change(w, out["change_id"], added, removed, number)
        out["notified"] = True
    return out


def _fold(conn, w: dict, res: checks.CheckResult, now, out: dict) -> None:
    kind = w["kind"]
    snap = conn.execute("SELECT hash, body FROM watch_snapshots WHERE watch_id=?", (w["id"],)).fetchone()
    cond = w.get("condition") or {"type": "any_change"}
    text_for_cond = res.text if kind in ("web", "file") else ""
    if snap is None:                                          # baseline: nothing to compare yet, nothing to notify
        met, _n = normalize.evaluate(cond, text_for_cond, changed=False)
        conn.execute("INSERT OR REPLACE INTO watch_snapshots (watch_id, hash, body, taken_at) VALUES (?,?,?,?)",
                     (w["id"], res.hash, res.snapshot_body(kind), store.iso(now)))
        conn.execute("UPDATE watches SET last_hash=?, condition_state=? WHERE id=?",
                     (res.hash, 1 if (met and cond["type"] not in ("any_change", "new_items", "new_files")) else 0, w["id"]))
        out["baseline"] = True
        return
    if snap["hash"] == res.hash:
        return
    changed, added, removed, diff, excerpt, new_count = _diff_structured(kind, snap["body"], res)
    out["changed"] = changed
    conn.execute("INSERT OR REPLACE INTO watch_snapshots (watch_id, hash, body, taken_at) VALUES (?,?,?,?)",
                 (w["id"], res.hash, res.snapshot_body(kind), store.iso(now)))
    conn.execute("UPDATE watches SET last_hash=? WHERE id=?", (res.hash, w["id"]))
    if not changed:
        return
    met, number = normalize.evaluate(cond, text_for_cond, changed=True, new_count=new_count)
    edge = cond["type"] not in ("any_change", "new_items", "new_files")
    hit = met and not (edge and w["condition_state"])
    if edge:
        conn.execute("UPDATE watches SET condition_state=? WHERE id=?", (1 if met else 0, w["id"]))
    cur = conn.execute(
        "INSERT INTO watch_changes (watch_id, ts, old_hash, new_hash, added, removed, diff, excerpt, condition_hit, taint) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (w["id"], store.iso(now), snap["hash"], res.hash, added, removed, diff, excerpt, 1 if hit else 0,
         notify.taint_of(kind)))
    out["change_id"] = cur.lastrowid
    if hit:
        conn.execute("UPDATE watches SET last_change_at=? WHERE id=?", (store.iso(now), w["id"]))
        out["pending_notify"] = (added, removed, number)


class WatchRunner:
    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._last_purge_day = ""

    def _expire(self, now) -> None:
        with store.connect() as conn:
            conn.execute("UPDATE watches SET status='expired' WHERE status IN ('active','paused','proposed','error') "
                         "AND expires_at IS NOT NULL AND expires_at <= ?", (store.iso(now),))

    async def tick(self) -> list[dict]:
        """Run every due check once. Returns one outcome dict per check (tests drive this directly)."""
        from hub.autonomy import killswitch
        if not enabled() or killswitch.is_paused():
            return []
        now = store.now_dt()
        self._expire(now)
        if store.day_key(now) != self._last_purge_day:
            self._last_purge_day = store.day_key(now)
            try:
                store.purge(now)
            except Exception:  # noqa: BLE001
                log.warning("watch purge failed", exc_info=True)
        with store.connect() as conn:
            due = [r for r in conn.execute(
                "SELECT * FROM watches WHERE status='active' AND next_check_at <= ? ORDER BY next_check_at LIMIT ?",
                (store.iso(now), DUE_BATCH)).fetchall()]
            daily = _daily(conn, store.day_key(now))
        if daily["checks"] >= DAILY_CHECKS or daily["bytes"] >= DAILY_BYTES:
            return []
        web_blocked = _web_blocked()
        sem = asyncio.Semaphore(CONCURRENCY)
        ts = hub_clock.get().time()

        async def one(row) -> dict | None:
            w = store._public(row)
            w.update(target=row["target"], etag=row["etag"], last_modified=row["last_modified"],
                     fail_count=row["fail_count"], condition_state=row["condition_state"])
            if w["kind"] in ("web", "feed"):
                if web_blocked:
                    with store.connect() as conn:
                        conn.execute("UPDATE watches SET pause_reason='local_only', next_check_at=? WHERE id=?",
                                     (store.iso(now + timedelta(seconds=300)), w["id"]))
                    return {"id": w["id"], "skipped": "local_only"}
                host = _host(w)
                wait = host_wait(host, ts)
                if wait > 0:
                    with store.connect() as conn:
                        conn.execute("UPDATE watches SET next_check_at=? WHERE id=?",
                                     (store.iso(now + timedelta(seconds=wait + 1)), w["id"]))
                    return {"id": w["id"], "skipped": "host_spacing"}
                _host_hits.setdefault(host, []).append(ts)
            async with sem:
                try:
                    res = await checks.run_check(w)
                except Exception as e:  # noqa: BLE001 - one bad watch must not stop the others
                    log.warning("watch %s check crashed: %s", w["id"], type(e).__name__)
                    res = checks.CheckResult(False, error=f"check failed: {type(e).__name__}")
            try:
                return apply_result(w, res, now)
            except Exception as e:  # noqa: BLE001 - a poison row must not block every watch behind it
                log.warning("watch %s result could not be stored: %s", w["id"], type(e).__name__)
                with store.connect() as conn:
                    conn.execute("UPDATE watches SET next_check_at=?, last_error=? WHERE id=?",
                                 (store.iso(now + timedelta(seconds=next_interval(w, 1, None))),
                                  "could not store the result", w["id"]))
                return {"id": w["id"], "ok": False, "error": "could not store the result"}

        results = await asyncio.gather(*(one(r) for r in due))
        return [r for r in results if r]

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("watch tick failed")
            await hub_clock.get().sleep(TICK_S)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.ensure_future(self._loop())

    async def stop(self) -> None:
        t, self._task = self._task, None
        if t is not None:
            t.cancel()
            await asyncio.gather(t, return_exceptions=True)


_runner = WatchRunner()


def get() -> WatchRunner:
    return _runner


def _start(rt) -> None:
    _runner.start()


async def _stop(rt) -> None:
    await _runner.stop()


COMPONENT = {"name": "watch", "init_tables": store.init_tables, "start": _start, "stop": _stop}
