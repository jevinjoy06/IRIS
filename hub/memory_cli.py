"""`python -m hub memory audit | purge` - find and remove bad facts. Never runs on its own.

  python -m hub memory audit [--db FILE] [--json]
      Read-only. Lists facts that fail the quality rules (assistant claims, transient
      state, tool output, secrets, expired inferred facts) with the reason for each.
  python -m hub memory purge --suspect [--yes] [--db FILE]
      Backs the DB up first (hub/backup.py), deletes only the flagged facts, prints each
      one removed. Without --yes it shows the list and asks.
  python -m hub memory upkeep [--db FILE] [--apply [--yes]] [--json]      (ME-04)
      Near-duplicate merge, importance decay, archive. Default is a read-only REPORT (ids and counts, no text).
      --apply backs the DB up first, then merges/archives/decays (nothing is ever deleted).
  python -m hub memory upkeep --undo RUN_ID [--db FILE]
      Reverses one applied run (backs up first). --status shows the last runs.
  python -m hub memory profile [list|show ID|stats] [--db FILE] [--json]      (PM-11, READ-ONLY)
      What IRIS has learned about you: ids, category, slot, confidence, source kind, state, age. Statement text is
      shown only with --text (list) and never for sensitive items; `show ID --reveal` prints a sensitive item to you.
  python -m hub memory profile forget ID --yes [--db FILE]
  python -m hub memory profile wipe --yes [--db FILE]
      Delete one learned item (and its linked fact) or everything learned. Each prints what it will delete, backs the
      database up first and refuses without --yes (exit 1). Exit codes: 0 ok, 1 not confirmed, 2 usage / not found,
      3 the hub is running on this database (--offline-ok overrides).
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

from hub import memory_quality as mq
from hub import paths


def find_suspects(db: Path) -> list[dict]:
    """Flagged facts in ``db`` (opened read-only), each with a ``reason``."""
    conn = sqlite3.connect(paths.sqlite_ro_uri(db), uri=True)
    conn.row_factory = sqlite3.Row
    try:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(facts)")}
        rows = conn.execute("SELECT * FROM facts ORDER BY id").fetchall()
    finally:
        conn.close()
    now = datetime.now(timezone.utc).isoformat()
    out = []
    for r in rows:
        d = dict(r)
        reason = mq.suspect_reason(d["content"])
        if reason is None and "expires_at" in cols and d.get("expires_at") and d["expires_at"] <= now:
            reason = "expired"
        if reason:
            out.append({"id": d["id"], "tier": d["tier"], "importance": d["importance"],
                        "source": d.get("source") or "legacy", "content": d["content"], "reason": reason})
    return out


def _db(args: argparse.Namespace) -> Path:
    if args.db:
        return Path(args.db)
    from hub import paths
    return paths.db_path()


def _print(items: list[dict]) -> None:
    for it in items:
        print(f"  #{it['id']:<4} [{it['tier']}, {it['importance']:.2f}, {it['source']}] "
              f"({it['reason']})  {it['content']}")


def cmd_audit(args: argparse.Namespace) -> int:
    db = _db(args)
    if not db.is_file():
        print(f"database not found: {db}", file=sys.stderr)
        return 2
    items = find_suspects(db)
    if args.json:
        print(json.dumps(items, indent=2))
    elif items:
        print(f"{len(items)} suspect fact(s) in {db}:")
        _print(items)
        print("Remove them with: python -m hub memory purge --suspect")
    else:
        print(f"No suspect facts in {db}.")
    return 1 if items else 0


def cmd_purge(args: argparse.Namespace) -> int:
    if not args.suspect:
        print("nothing to do: pass --suspect to remove flagged facts", file=sys.stderr)
        return 2
    db = _db(args)
    if not db.is_file():
        print(f"database not found: {db}", file=sys.stderr)
        return 2
    items = find_suspects(db)
    if not items:
        print("No suspect facts; nothing removed.")
        return 0
    if not getattr(args, "offline_ok", False) and _live_hub_db(db):
        print("The hub appears to be running on this database: stop it first, or pass --offline-ok to override.",
              file=sys.stderr)
        return 3
    print(f"{len(items)} suspect fact(s) would be removed:")
    _print(items)
    if not args.yes:
        if not sys.stdin.isatty():
            print("Not removing anything: re-run with --yes to confirm.", file=sys.stderr)
            return 1
        if input("Delete these? [y/N] ").strip().lower() not in ("y", "yes"):
            print("Aborted; nothing removed.")
            return 1
    from hub import backup
    bak = backup.make_backup(src=db, dest=db.parent / "backups")
    print(f"Backup written: {bak}")
    conn = sqlite3.connect(str(db))
    try:
        with conn:
            for it in items:
                conn.execute("DELETE FROM facts WHERE id = ?", (it["id"],))
    finally:
        conn.close()
    for it in items:
        print(f"removed #{it['id']}: {it['content']}")
    return 0


def _open_rw(db: Path) -> sqlite3.Connection:
    from hub import memory_upkeep
    from hub.semantic import store
    conn = sqlite3.connect(str(db), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.isolation_level = None
    store.heal(conn)
    memory_upkeep.ensure_schema(conn)
    return conn


def _live_hub_db(db: Path) -> bool:
    """True when ``db`` is the hub's own database and a hub is listening (the same plain TCP check ``backup`` uses before a
    restore; it sends nothing). Any other file, such as a copy or a test database, is never blocked."""
    try:
        from hub import backup, paths
        if db.resolve() != paths.db_path().resolve():
            return False
        return bool(backup._hub_running())
    except Exception:  # noqa: BLE001 - cannot tell: refuse (the owner can say --offline-ok)
        return True


def cmd_upkeep(args: argparse.Namespace) -> int:
    from hub import memory_upkeep as up
    db = _db(args)
    if not db.is_file():
        print(f"database not found: {db}", file=sys.stderr)
        return 2
    if args.status:
        conn = sqlite3.connect(paths.sqlite_ro_uri(db), uri=True)
        conn.row_factory = sqlite3.Row
        try:
            out = up.status(conn)
        finally:
            conn.close()
        print(json.dumps(out, indent=2))
        return 0
    mutating = bool(args.undo or args.apply)
    if mutating and not args.offline_ok and _live_hub_db(db):
        print("The hub appears to be running on this database: stop it first, or pass --offline-ok to override.",
              file=sys.stderr)
        return 3
    if mutating:
        if not args.yes:
            if not sys.stdin.isatty():
                print("Not changing anything: re-run with --yes to confirm.", file=sys.stderr)
                return 1
            if input("Back up the database and make these changes? [y/N] ").strip().lower() not in ("y", "yes"):
                print("Aborted; nothing changed.")
                return 1
        from hub import backup
        print(f"Backup written: {backup.make_backup(src=db, dest=db.parent / 'backups')}")
        conn = _open_rw(db)
    else:
        conn = sqlite3.connect(paths.sqlite_ro_uri(db), uri=True)
        conn.row_factory = sqlite3.Row
    try:
        if args.undo:
            try:
                counts = up.undo(conn, args.undo)
            except KeyError:
                print(f"no such run: {args.undo}", file=sys.stderr)
                return 2
            if counts.get("already_undone"):
                print(f"run {args.undo} was already undone; nothing changed")
                return 0
            extra = f", {counts['keeper_edited']} kept archived (the kept fact was edited)" if counts.get("keeper_edited") else ""
            print(f"undone run {args.undo}: {counts['restored']} restored, {counts['skipped']} skipped (changed since){extra}")
            return 0
        res = up.run_once(conn, apply=bool(args.apply), record=bool(args.apply), emit=False, sleep=0.0)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        mode = "APPLIED" if args.apply else "DRY RUN (nothing changed; pass --apply to act)"
        print(f"{mode} run {res['run_id']} [{res['state']}]: scanned {res['scanned']}, merged {len(res['merged'])}, "
              f"archived {len(res['archived'])}, decayed {len(res['decayed'])}")
        for k in ("merged", "archived"):
            if res[k]:
                print(f"  {k} fact ids: {', '.join(map(str, res[k][:50]))}")
        if args.apply:
            print(f"Undo with: python -m hub memory upkeep --undo {res['run_id']}")
    return 0 if res["state"] in ("done", "partial") else 1


# ---------------------------------------------------------------------------------------- PM-11 personal model
def _item_id(text: str) -> int:
    if not text.isascii() or not text.isdigit() or not 0 < int(text) < 2**62:
        raise argparse.ArgumentTypeError("item id must be a positive whole number")
    return int(text)


def _ps():
    from hub import personal_status
    return personal_status


def _open_ro(args: argparse.Namespace):
    db = _db(args)
    if not db.is_file():
        print(f"database not found: {db}", file=sys.stderr)
        return None
    try:
        return _ps().connect_ro(db)
    except sqlite3.Error as e:
        print(f"cannot open database read-only: {type(e).__name__}", file=sys.stderr)
        return None


def _fmt_row(r: dict, show_text: bool) -> str:
    ps = _ps()
    age = "?" if r["age_days"] is None else f"{r['age_days']}d"
    line = (f"  #{r['id']:<4} {ps.safe(r['category'], 20)}/{ps.safe(r['slot'], 48)}  {ps.safe(r['state'], 12)}  "
            f"conf {float(r['confidence']):.2f}  {ps.safe(r['source_kind'], 24)}  {age}"
            + ("  [sensitive: text hidden]" if r["sensitive"] else ""))
    if show_text and r["text"] is not None:
        line += f"  {ps.safe(r['text'], 200)}"
    return line


def cmd_profile_list(args: argparse.Namespace) -> int:
    conn = _open_ro(args)
    if conn is None:
        return 2
    try:
        rows = _ps().list_rows(conn, person=args.person, category=args.category, state=args.state)
    except sqlite3.Error as e:
        print(f"cannot read profile: {type(e).__name__}", file=sys.stderr)
        return 2
    finally:
        conn.close()
    show_text = bool(getattr(args, "text", False))
    if args.json:
        print(json.dumps([{k: v for k, v in r.items() if show_text or k != "text"} for r in rows], indent=2))
    elif rows:
        print(f"{len(rows)} learned item(s):")
        for r in rows:
            print(_fmt_row(r, show_text))
        print("Forget one with: python -m hub memory profile forget ID --yes")
    else:
        print("IRIS has learned nothing about you yet.")
    return 0


def cmd_profile_show(args: argparse.Namespace) -> int:
    conn = _open_ro(args)
    if conn is None:
        return 2
    try:
        d = _ps().get_row(conn, args.id, reveal=bool(args.reveal))
    except sqlite3.Error as e:
        print(f"cannot read profile: {type(e).__name__}", file=sys.stderr)
        return 2
    finally:
        conn.close()
    if d is None:
        print(f"no such item: {args.id}", file=sys.stderr)
        return 2
    d["age_days"] = _ps().age_days(d.get("created_at"))
    if args.json:
        print(json.dumps(d, indent=2, default=str))
        return 0
    ps = _ps()
    print(f"#{d['id']} {ps.safe(d['category'], 20)}/{ps.safe(d['slot'], 48)} person={ps.safe(d['person_id'], 40)}")
    print(f"  state {ps.safe(d['user_state'], 12)}, confidence {float(d['confidence']):.2f}, source {ps.safe(d['source_kind'], 24)}, "
          f"age {d['age_days']}d, version {d['version']}, evidence {d['evidence']}, history {d['history']}")
    if d["statement"] is None:
        print("  statement: hidden (sensitive item); show it with --reveal")
    else:
        print(f"  statement: {ps.safe(d['statement'], 200)}")
    return 0


def cmd_profile_stats(args: argparse.Namespace) -> int:
    db = _db(args)
    if not db.is_file():
        print(f"database not found: {db}", file=sys.stderr)
        return 2
    st = _ps().read_status(db)
    if args.json:
        print(json.dumps(st, indent=2))
    else:
        print(_ps().summary_line(st))
    return 2 if "error" in st else 0


def _profile_guard(args: argparse.Namespace) -> Path | int:
    """Common preconditions of a destructive profile command: the db exists and no live hub owns it."""
    db = _db(args)
    if not db.is_file():
        print(f"database not found: {db}", file=sys.stderr)
        return 2
    if not args.offline_ok and _live_hub_db(db):
        print("The hub appears to be running on this database: stop it first, or pass --offline-ok to override.",
              file=sys.stderr)
        return 3
    return db


def _confirmed(args: argparse.Namespace, what: str) -> bool:
    if args.yes:
        return True
    print(f"Not deleting anything: {what} would be deleted. Re-run with --yes to confirm.", file=sys.stderr)
    return False


class _UsingDb:
    """Point ``hub.memory`` at ``db`` for the duration of a command (the store goes through ``memory._connect``)."""

    def __init__(self, db: Path) -> None:
        self.db = db

    def __enter__(self):
        from hub import memory
        self._memory, self._prev = memory, memory._DB_PATH
        memory._DB_PATH = self.db
        return self

    def __exit__(self, *exc) -> None:
        self._memory._DB_PATH = self._prev


def cmd_profile_forget(args: argparse.Namespace) -> int:
    g = _profile_guard(args)
    if isinstance(g, int):
        return g
    conn = _ps().connect_ro(g)
    try:
        d = _ps().get_row(conn, args.id)
    except sqlite3.Error as e:
        print(f"cannot read profile: {type(e).__name__}", file=sys.stderr)
        return 2
    finally:
        conn.close()
    if d is None:
        print(f"no such item: {args.id}", file=sys.stderr)
        return 2
    ps = _ps()
    print(f"Will delete item #{d['id']} ({ps.safe(d['category'], 20)}/{ps.safe(d['slot'], 48)}), its {d['evidence']} evidence "
          f"and {d['history']} history row(s)" + (f", and linked fact #{d['fact_id']}" if d["fact_id"] else "")
          + ". A forgotten marker (digest, no text) stops it being silently re-learned.")
    if not _confirmed(args, f"item #{d['id']}"):
        return 1
    from hub import backup
    print(f"Backup written: {backup.make_backup(src=g, dest=g.parent / 'backups')}")
    from hub.personal import store
    with _UsingDb(g):
        gone = store.forget(d["id"])
    print(f"forgot #{d['id']}" if gone else f"#{d['id']} was already gone")
    return 0


def wipe_profile(db: Path) -> dict:
    """Delete every row of every personal-model table (and the facts the items were linked to). Returns counts only."""
    from hub import memory
    from hub.personal import store
    cleared: dict[str, int] = {}
    with _UsingDb(db):
        conn = memory._connect()
        try:
            have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            fact_ids = ([r[0] for r in conn.execute("SELECT fact_id FROM profile_items WHERE fact_id IS NOT NULL")]
                        if "profile_items" in have else [])
            with conn:
                for t in store.TABLES:                       # closed constant list, never user input
                    if t in have:
                        cleared[t] = conn.execute(f"DELETE FROM {t}").rowcount
        finally:
            conn.close()
        for fid in fact_ids:
            memory.delete_fact(fid)
        memory._invalidate_summaries()
    cleared["facts"] = len(fact_ids)
    return cleared


def cmd_profile_wipe(args: argparse.Namespace) -> int:
    g = _profile_guard(args)
    if isinstance(g, int):
        return g
    st = _ps().read_status(g)
    if "error" in st:
        print(f"cannot read profile: {st['error']}", file=sys.stderr)
        return 2
    c = st["counts"]
    print("Will delete EVERYTHING IRIS learned about you: " + ", ".join(f"{n} {t.removeprefix('profile_')}" for t, n in c.items())
          + " (including the forgotten markers, so anything may be learned again), plus the facts the items were linked to.")
    if not _confirmed(args, "all learned items"):
        return 1
    from hub import backup
    print(f"Backup written: {backup.make_backup(src=g, dest=g.parent / 'backups')}")
    cleared = wipe_profile(g)
    print("wiped: " + ", ".join(f"{t}={n}" for t, n in cleared.items()))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m hub memory", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("audit", help="list suspect facts (read-only)")
    a.add_argument("--db", help="database file (default: the hub's iris.db)")
    a.add_argument("--json", action="store_true")
    a.set_defaults(fn=cmd_audit)
    p = sub.add_parser("purge", help="delete suspect facts (backs up first)")
    p.add_argument("--suspect", action="store_true", help="remove facts the audit flags")
    p.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    p.add_argument("--offline-ok", action="store_true", help="allow while the hub is running")
    p.add_argument("--db", help="database file (default: the hub's iris.db)")
    p.set_defaults(fn=cmd_purge)
    u = sub.add_parser("upkeep", help="merge near-duplicate facts, decay and archive stale ones (report-only by default)")
    u.add_argument("--apply", action="store_true", help="make the changes (backs up first)")
    u.add_argument("--undo", metavar="RUN_ID", help="reverse one applied run")
    u.add_argument("--status", action="store_true", help="show the last runs and counts")
    u.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    u.add_argument("--offline-ok", action="store_true", help="allow --apply/--undo while the hub is running")
    u.add_argument("--json", action="store_true")
    u.add_argument("--db", help="database file (default: the hub's iris.db)")
    u.set_defaults(fn=cmd_upkeep)
    pr = sub.add_parser("profile", help="what IRIS learned about you: list/show/stats (read-only); forget/wipe need --yes")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", default=argparse.SUPPRESS, help="database file (default: the hub's iris.db)")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    pr.add_argument("--db", help="database file (default: the hub's iris.db)")
    pr.add_argument("--json", action="store_true")
    pr.add_argument("--person")
    pr.add_argument("--category")
    pr.add_argument("--state")
    pr.add_argument("--text", action="store_true", help="include statement text of non-sensitive items")
    pr.set_defaults(fn=cmd_profile_list)
    psub = pr.add_subparsers(dest="pcmd")
    pl = psub.add_parser("list", parents=[common], help="list learned items (read-only)")
    pl.add_argument("--person", default=argparse.SUPPRESS)
    pl.add_argument("--category", default=argparse.SUPPRESS)
    pl.add_argument("--state", default=argparse.SUPPRESS)
    pl.add_argument("--text", action="store_true", default=argparse.SUPPRESS, help="include statement text of non-sensitive items")
    pl.set_defaults(fn=cmd_profile_list)
    psh = psub.add_parser("show", parents=[common], help="one item (read-only)")
    psh.add_argument("id", type=_item_id)
    psh.add_argument("--reveal", action="store_true", help="also print the statement of a sensitive item")
    psh.set_defaults(fn=cmd_profile_show)
    pst = psub.add_parser("stats", parents=[common], help="counts only (read-only)")
    pst.set_defaults(fn=cmd_profile_stats)
    for name, fn, hlp in (("forget", cmd_profile_forget, "delete one learned item (needs --yes)"),
                          ("wipe", cmd_profile_wipe, "delete everything learned (needs --yes)")):
        pd = psub.add_parser(name, parents=[common], help=hlp)
        if name == "forget":
            pd.add_argument("id", type=_item_id)
        pd.add_argument("--yes", action="store_true", help="confirm the deletion")
        pd.add_argument("--offline-ok", action="store_true", help="allow while the hub is running")
        pd.set_defaults(fn=fn)
    args = ap.parse_args(argv)
    if not hasattr(args, "db"):
        args.db = None
    if not hasattr(args, "json"):
        args.json = False
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
