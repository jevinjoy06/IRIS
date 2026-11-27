"""``python -m hub log``: read the hub's conversation log without the hub.

    python -m hub log --follow                 tail hub.log (coloured by level)
    python -m hub log --sessions               list conversations
    python -m hub log --session last           print the merged transcript
    python -m hub log --export last --format md -o chat.md
    python -m hub log --search "desktop"
    python -m hub log --purge --older-than 30d             dry run
    python -m hub log --purge --older-than 30d --apply     asks, then deletes
    python -m hub log --purge --label LIVE-TEST --apply    drop the live-device-check conversations

Reads SQLite directly (read-only; works while the hub is down). ``--db`` /
``--log`` override the paths. Output is ASCII-safe on cp1252 consoles.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

from hub import logs, logview

HUB_DIR = Path(__file__).resolve().parent
_LEVEL_COLORS = {"DEBUG": "2", "INFO": "0", "WARNING": "33", "WARN": "33", "ERROR": "31",
                 "CRITICAL": "1;31"}


def _setup_stdout() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # never crash on a cp1252 console
        except (AttributeError, ValueError):
            pass


def _ascii(text: str) -> str:
    """Sanitise DB/log-derived text (no terminal escapes survive), then make it
    encodable. Colour codes are added by this tool AFTER this step, never from data."""
    return _enc(logs.sanitize(text))


def _enc(text: str) -> str:
    """Replace what a legacy console cannot show; keeps the output one encoding."""
    enc = getattr(sys.stdout, "encoding", None) or "ascii"
    try:
        return text.encode(enc, errors="replace").decode(enc, errors="replace")
    except LookupError:
        return text.encode("ascii", errors="replace").decode("ascii")


def default_db_path() -> Path:
    name = os.environ.get("DB_PATH")
    if not name:
        env = HUB_DIR / ".env"
        if env.exists():
            for line in env.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.strip().startswith("DB_PATH="):
                    name = line.split("=", 1)[1].strip().strip("'\"")
    return HUB_DIR / (name or "iris.db")


def _color_on() -> bool:
    return sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def _paint(code: str, text: str, on: bool) -> str:
    return f"\x1b[{code}m{text}\x1b[0m" if on and code != "0" else text


def color_line(line: str, on: bool) -> str:
    line = logs.sanitize(line)  # data first, our own colour codes after
    for lvl, code in _LEVEL_COLORS.items():
        if f" {lvl} " in line[:40] or f" {lvl:<5} " in line[:40]:
            return _paint(code, line, on)
    return line


def _when(ts: str | None) -> str:
    t = logview._ts(ts)
    return datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M") if t else "-"


# --------------------------------------------------------------------------- commands

def cmd_sessions(conn: sqlite3.Connection, limit: int, q: str | None) -> int:
    data = logview.list_sessions(conn, limit=limit, q=q)
    if not data["sessions"]:
        print("No conversations recorded yet.")
        return 0
    print(f"{'ID':<9}{'WHEN':<17}{'MSG':>4}{'TOOL':>5}{'TASK':>5}  {'OUTCOMES':<18}LABEL / FIRST MESSAGE")
    for s in data["sessions"]:
        outc = _oneline(",".join(f"{k}:{v}" for k, v in s["outcomes"].items()) or "-", 18)
        title = s["label"] or s["preview"] or "(empty)"
        print(_ascii(f"{_oneline(s['session_id'][:8], 8):<9}{_when(s['last_active']):<17}{s['messages']:>4}"
                     f"{s['tool_calls']:>5}{s['tasks']:>5}  {outc:<18}{logview._clip(title, 60)}"))
    if data["total"] > len(data["sessions"]):
        print(f"... {data['total'] - len(data['sessions'])} more (use --limit)")
    return 0


_INDENT = " " * 16


def _oneline(value, limit: int = 200) -> str:
    """THE helper for every data-derived field in an output line: sanitised,
    redacted, newlines shown as a literal \\n, clipped. A value can therefore never
    start a new line that looks like one of ours."""
    return logs.oneline(value, limit)


def _body(text: str) -> str:
    """Message text. Multi-line bodies keep their line breaks for readability,
    but every continuation line is marked '|' and indented, so no line of data
    can pass for a CLI line (a forged timestamp or 'IRIS>' prompt)."""
    return logs.sanitize(text or "").replace(chr(10), chr(10) + _INDENT + "| ")


def render_text(tr: dict) -> str:
    """Plain-text transcript (ASCII markers). Our own structure is the only thing
    that begins a line at column 0."""
    c = tr["counts"]
    out = [f"== {_oneline(tr.get('label') or tr['session_id'][:8], 120)} == {_oneline(tr['session_id'], 80)}",
           f"   {_when(tr['started_at'])}  {logview._dur(tr['duration_s'])}  "
           f"{c['messages']} messages, {c['tool_calls']} tool calls "
           f"({c['failed_tool_calls']} failed), {c['tasks']} tasks", ""]
    perm = tr.get("permissions") or {}
    if perm.get("prompts"):
        out.insert(2, f"   {perm['prompts']} permission prompts: {perm.get('approved', 0)} approved, "
                      f"{perm.get('denied', 0)} denied, {perm.get('timeout', 0)} timed out, "
                      f"{perm.get('auto_scope', 0)} auto, {perm.get('pending', 0)} waiting")
    for it in tr["items"]:
        clock = logview._fmt_clock(it["ts"])
        t = it["type"]
        if t == "user":
            out.append(f"{clock}  YOU   {_body(it['text'])}")
        elif t == "assistant":
            meta = it.get("meta") or {}
            via = " ".join(_oneline(x, 60) for x in (meta.get("triage"), meta.get("served_by")) if x)
            out.append(f"{clock}  IRIS  {_body(it['text'])}" + (f"   [{via}]" if via else ""))
        elif t == "tool":
            flag = "!" if it["ok"] is False else " "
            out.append(f"{clock}  {flag} tool  {_oneline(logview._tool_headline(it), 200)}")
            args = _oneline(logview._fmt_args(it.get("args") or {}), 200)
            if args:
                out.append(f"                 args: {args}")
            if it.get("result"):
                out.append(f"                 result: {_oneline(it['result'], 200)}"
                           + (" (truncated)" if it.get("result_truncated") else ""))
        else:
            mark = {"error": "!!", "warn": "! "}.get(it["level"], "  ")
            detail = f" - {_oneline(it['detail'], 160)}" if it.get("detail") else ""
            out.append(f"{clock}  {mark} {_oneline(it['tag'], 30)}: {_oneline(it['title'], 300)}{detail}")
    return "\n".join(out)


def _resolve(conn: sqlite3.Connection, ident: str) -> str | None:
    sid = logview.resolve_session_id(conn, ident)
    if sid is None:
        print(f"No such conversation: {ident!r}. Try: python -m hub log --sessions", file=sys.stderr)
    return sid


def cmd_session(conn: sqlite3.Connection, ident: str, full: bool) -> int:
    sid = _resolve(conn, ident)
    if sid is None:
        return 1
    print(_ascii(render_text(logview.build_transcript(conn, sid, full=full))))
    return 0


def cmd_export(conn: sqlite3.Connection, ident: str, fmt: str, out: str | None) -> int:
    sid = _resolve(conn, ident)
    if sid is None:
        return 1
    tr = logview.build_transcript(conn, sid)
    text = logview.to_json(tr) if fmt == "json" else logview.to_markdown(tr)
    if out:
        Path(out).write_text(text, encoding="utf-8")
        print(f"Wrote {out} ({len(text)} chars, secrets redacted)")
    else:
        sys.stdout.write(_ascii(text))
    return 0


def cmd_search(conn: sqlite3.Connection, q: str, limit: int) -> int:
    hits = logview.search(conn, q, limit=limit)
    if not hits:
        print(f"No matches for {q!r}.")
        return 0
    for h in hits:
        who = _oneline(h.get("role") or h.get("kind") or "", 12)
        sid = (h["session_id"] or "-------")[:8]
        print(_ascii(f"{sid}  {_when(h['ts'])}  {h['source']:<8} {who or '':<12} {h['snippet']}"))
    return 0


def cmd_purge(db: Path, older: str, apply: bool, assume_yes: bool) -> int:
    try:
        age = logview.parse_age(older)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2
    conn = sqlite3.connect(str(db), timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        plan = logview.purge(conn, age, dry_run=True)
        print(f"Older than {older}: {plan['sessions']} conversations, {plan['turns']} turns, "
              f"{plan['activity']} activity rows (before {plan['cutoff'][:19]}Z).")
        if not apply:
            print("Dry run: nothing deleted. Add --apply to delete.")
            return 0
        if plan["sessions"] == 0 and plan["activity"] == 0:
            print("Nothing to delete.")
            return 0
        if not assume_yes:
            try:
                answer = input("Delete these permanently? Type 'yes' to confirm: ")
            except EOFError:
                answer = ""
            if answer.strip().lower() != "yes":
                print("Cancelled.")
                return 1
        done = logview.purge(conn, age, dry_run=False)
        print(f"Deleted {done['sessions']} conversations, {done['turns']} turns, "
              f"{done['activity']} activity rows.")
        return 0
    finally:
        conn.close()


def cmd_purge_label(db: Path, label: str, apply: bool, assume_yes: bool) -> int:
    conn = sqlite3.connect(str(db), timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        plan = logview.purge_label(conn, label, dry_run=True)
        print(f"Label {label!r}: {plan['sessions']} conversations, {plan['turns']} turns, "
              f"{plan['activity']} activity rows.")
        if not apply:
            print("Dry run: nothing deleted. Add --apply to delete.")
            return 0
        if plan["sessions"] == 0:
            print("Nothing to delete.")
            return 0
        if not assume_yes:
            try:
                answer = input("Delete these permanently? Type 'yes' to confirm: ")
            except EOFError:
                answer = ""
            if answer.strip().lower() != "yes":
                print("Cancelled.")
                return 1
        done = logview.purge_label(conn, label, dry_run=False)
        print(f"Deleted {done['sessions']} conversations, {done['turns']} turns, "
              f"{done['activity']} activity rows.")
        return 0
    finally:
        conn.close()


def cmd_follow(path: Path, lines: int, once: bool = False) -> int:
    on = _color_on()
    if not path.exists():
        print(f"No log file yet at {path}. Start the hub (it creates it) or pass --log.",
              file=sys.stderr)
        return 1
    print(_ascii(f"-- following {path} (Ctrl+C to stop)"), flush=True)
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        tail = f.readlines()[-max(0, lines):] if lines else []
        for ln in tail:
            print(_enc(color_line(ln.rstrip("\n"), on)))
        if once:
            return 0
        sys.stdout.flush()
        try:
            while True:
                where = f.tell()
                ln = f.readline()
                if ln.endswith("\n"):
                    print(_enc(color_line(ln.rstrip("\n"), on)), flush=True)
                    continue
                f.seek(where)  # partial line: wait for the rest
                time.sleep(0.4)
                try:  # rotated under us (size shrank)?
                    if path.stat().st_size < where:
                        f.close()
                        return cmd_follow(path, 0)
                except OSError:
                    pass
        except KeyboardInterrupt:
            print()
    return 0


# --------------------------------------------------------------------------- entry

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m hub log", description=__doc__.split("\n\n")[0])
    g = p.add_argument_group("actions (pick one; default: --sessions)")
    g.add_argument("--follow", "-f", action="store_true", help="tail hub.log, coloured by level")
    g.add_argument("--sessions", action="store_true", help="list conversations")
    g.add_argument("--session", metavar="ID", help="print a merged transcript (id, prefix or 'last')")
    g.add_argument("--export", metavar="ID", help="export a conversation (id, prefix or 'last')")
    g.add_argument("--search", metavar="TEXT", help="search messages, tool results and activity")
    g.add_argument("--purge", action="store_true", help="delete old conversations (dry run unless --apply)")
    p.add_argument("--format", choices=("md", "json"), default="md", help="export format")
    p.add_argument("-o", "--output", help="write the export to this file")
    p.add_argument("--older-than", default="30d", help="purge age, e.g. 30d, 12h, 2w (default 30d)")
    p.add_argument("--label", metavar="PREFIX", help="with --purge: delete conversations whose label starts "
                   "with PREFIX (e.g. LIVE-TEST) instead of by age")
    p.add_argument("--apply", action="store_true", help="really delete (asks first)")
    p.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    p.add_argument("--full", action="store_true", help="do not truncate tool results")
    p.add_argument("--limit", type=int, default=25, help="rows for --sessions/--search")
    p.add_argument("--lines", type=int, default=20, help="history lines shown by --follow")
    p.add_argument("--db", help="SQLite file (default: hub/iris.db or DB_PATH)")
    p.add_argument("--log", help="hub.log path (default: IRIS_LOG_DIR or the per-user log dir)")
    return p


def main(argv: list[str] | None = None) -> int:
    _setup_stdout()
    args = build_parser().parse_args(argv)
    db = Path(args.db) if args.db else default_db_path()
    if args.follow:
        return cmd_follow(Path(args.log) if args.log else logs.log_path(), args.lines)
    if args.purge:
        if not db.exists():
            print(f"database not found: {db}", file=sys.stderr)
            return 1
        if args.label:
            return cmd_purge_label(db, args.label, args.apply, args.yes)
        return cmd_purge(db, args.older_than, args.apply, args.yes)
    try:
        conn = logview.connect_readonly(db)
    except (FileNotFoundError, sqlite3.Error) as e:
        print(f"Cannot open the database ({e}). Use --db PATH.", file=sys.stderr)
        return 1
    try:
        if args.session:
            return cmd_session(conn, args.session, args.full)
        if args.export:
            return cmd_export(conn, args.export, args.format, args.output)
        if args.search:
            return cmd_search(conn, args.search, args.limit)
        return cmd_sessions(conn, args.limit, None)
    except sqlite3.Error as e:
        print(f"Database error: {e}", file=sys.stderr)
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
