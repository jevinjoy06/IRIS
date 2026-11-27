"""``python -m hub trace``: read per-turn traces without the hub (read-only SQLite).

    python -m hub trace --last 20               waterfall per turn
    python -m hub trace --stats [--since 24h]   p50/p95 per stage and triage class
    python -m hub trace --slow 10               the slowest turns
    python -m hub trace --json                  machine output (any mode)
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from hub import logcli, logview, trace


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m hub trace", description="Per-turn latency traces.")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--last", type=int, metavar="N", help="show the last N turns (default 20)")
    g.add_argument("--stats", action="store_true", help="p50/p95 per stage and class")
    g.add_argument("--slow", type=int, metavar="N", help="show the N slowest turns")
    p.add_argument("--since", help="with --stats: window such as 24h or 7d")
    p.add_argument("--json", action="store_true")
    p.add_argument("--db", help="database path (default: the hub's)")
    return p


def main(argv: list[str] | None = None) -> int:
    logcli._setup_stdout()
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as e:
        return int(e.code or 0)
    db = Path(args.db) if args.db else logcli.default_db_path()
    try:
        conn = logview.connect_readonly(db)
    except (FileNotFoundError, sqlite3.Error) as e:
        print(f"Cannot open the database ({e}). Use --db PATH.", file=sys.stderr)
        return 1
    try:
        if args.stats:
            try:
                since = trace.parse_since(args.since)
            except ValueError as e:
                print(str(e), file=sys.stderr)
                return 2
            data = trace.stats(conn, since)
            if args.json:
                print(json.dumps(data, indent=2))
                return 0
            print(f"turns={data['turns']}  total p50={data['total']['p50']:.0f}ms p95={data['total']['p95']:.0f}ms")
            for title, group in (("stage", data["stages"]), ("class", data["classes"])):
                for name, s in group.items():
                    print(f"  {title:<6}{name:<16}n={s['n']:<5}p50={s['p50']:.0f}ms  p95={s['p95']:.0f}ms")
            return 0
        rows = trace.slowest(conn, args.slow) if args.slow else trace.recent(conn, args.last or 20)
        if args.json:
            print(json.dumps(rows, indent=2))
        else:
            for r in rows:
                print(logcli._ascii(trace.waterfall(r)))
            if not rows:
                print("no traces recorded yet")
        return 0
    except sqlite3.Error as e:
        print(f"Database error: {e}", file=sys.stderr)
        return 1
    finally:
        conn.close()
