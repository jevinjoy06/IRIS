"""``python -m hub forge list|show|approve|reject|retire|export|import|status`` (chunk F4-c).

Runs on the hub machine as the OWNER (the local console). It reads the forge store directly, so it works with the hub
stopped (like ``hub memory`` / ``hub backup``), but it respects the Labs switch and the kill switch: every command except
``status`` is refused while the forge is off. Approving needs the owner to read the card, wait a visible 5 second
countdown and TYPE the tool's title; it needs an interactive terminal (a piped ``yes`` is refused). All real checks live
in ``hub.forge.api.approve_core`` (this module never mints an approval). There is deliberately no command that lowers a
tool's risk.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import time
from pathlib import Path
from typing import Callable

from hub.forge import api
from hub.forge import lifecycle as lc

# test seams
_sleep: Callable[[float], None] = time.sleep
_input: Callable[[str], str] | None = None          # None = the real console (interactive terminal required)
_out: Callable[[str], None] = print
_password: Callable[[str], str] = getpass.getpass


class CliError(Exception):
    def __init__(self, msg: str, code: int = 1) -> None:
        super().__init__(msg)
        self.code = code


def _ask(prompt: str) -> str:
    if _input is not None:
        return _input(prompt)
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise CliError("this needs an interactive terminal: approval is typed by the owner, never piped", 2)
    return input(prompt)


def _boot() -> None:
    from hub import labs, memory  # noqa: F401 - importing labs installs the forge.enabled() provider
    memory.init_db()


def _require_live() -> None:
    from hub import forge, labs
    if not labs.enabled():
        raise CliError("the Tool Forge is off: Labs is switched off (Settings > Labs, or IRIS_LABS=1)", 3)
    if not forge.enabled():
        raise CliError("the Tool Forge is off (forge_enabled is false, the kill switch is on, or IRIS_FORGE=0)", 3)


def _card_lines(v, life) -> list[str]:
    d = api.tool_detail(api.get_store(), life, v)
    lines = [f"Tool: {d['name']}  (title written by IRIS: {d.get('title')})", f"Confirmation code: {api.confirm_phrase(d['name'], d['hash'])}", f"Version: {d['hash']}", f"Now at: {d['tier']}",
             f"Risk: {', '.join(d['effective_risk']) or 'none'}", d.get("provenance_banner", "")]
    lines += ["  - " + x for x in d.get("what_it_can_touch", [])]
    if d.get("diff") and d["diff"]["code"]:
        lines += ["Changes since the previous version:", d["diff"]["code"][:3000]]
    lines += ["Code:", d.get("code", "")[:6000]]
    return lines


def cmd_status(a) -> int:
    from hub import forge, labs
    from hub.forge import runtime
    live = bool(labs.enabled() and forge.enabled())
    if not live or not runtime.store_exists():       # F6-3: a read-only command never creates forge.db
        why = "forge is off" if not live else "forge is on"
        _out(json.dumps({"enabled": live, "labs": bool(labs.enabled()), "store": None,
                         "message": f"{why} / no store (nothing has been created)"}, indent=2, sort_keys=True))
        return 0
    out = api.status_view(api.get_store())
    _out(json.dumps(out, indent=2, sort_keys=True))
    return 0


def cmd_list(a) -> int:
    _require_live()
    rows = api.list_tools(api.get_store(), api.get_lifecycle())
    if a.json:
        _out(json.dumps(rows))
    for r in rows:
        if not a.json:
            _out(f"{r['name']:<28} {r['tier']:<18} risk={','.join(r['effective_risk']) or 'none':<24} {r['summary'][:60]}")
    return 0


def cmd_show(a) -> int:
    _require_live()
    store, life = api.get_store(), api.get_lifecycle()
    v = api.pick_version(store, a.name, a.hash)
    d = api.tool_detail(store, life, v)
    if a.json:
        _out(json.dumps(d))
    else:
        for line in _card_lines(v, life):
            _out(line)
    return 0


def cmd_approve(a) -> int:
    _require_live()
    store, life = api.get_store(), api.get_lifecycle()
    v = api.pick_version(store, a.name, a.hash)
    to = a.to or api.NEXT_RUNG.get(v.tier)
    if not to:
        raise CliError(f"a tool at {v.tier} cannot be approved", 1)
    card = api.issue_card(store, v, to, "console")
    for line in _card_lines(v, life):
        _out(line)
    _out(f"\nApproving moves it from {v.tier} to {to}.")
    for left in range(int(api.MIN_SHOW_S), 0, -1):
        _out(f"  read the card... {left}")
        _sleep(1.0)
    _out(f"(The title above was written by IRIS and is for reading only.)")
    _out(f"To approve, type exactly: {card['type_to_confirm']}")
    typed = _ask("Type that text to approve (anything else cancels): ")
    try:
        res = api.approve_core(store=store, life=life, name=v.name, hash=v.hash, to=to, typed_confirm=typed,
                               card_id=card["card"], shown_at=card["shown_at"], pid="console", channel="console")
    except api.Refusal as r:
        _out(f"refused ({r.code}): {r.reason}")
        return 1
    _out(f"approved: {res['name']} {res['from']} -> {res['to']}")
    return 0


def _tighten(a, to: str) -> int:
    _require_live()
    store, life = api.get_store(), api.get_lifecycle()
    v = api.pick_version(store, a.name, a.hash)
    try:
        res = api.tighten(life, store, v.name, v.hash, to, channel="console")
    except api.Refusal as r:
        _out(f"refused ({r.code}): {r.reason}")
        return 1
    _out(f"{res['name']}: {res['from']} -> {res['to']}")
    return 0


def cmd_reject(a) -> int:
    return _tighten(a, "rejected")


def cmd_retire(a) -> int:
    return _tighten(a, "retired")


def _pw(a) -> str | None:
    if a.password_env:
        v = os.environ.get(a.password_env)
        if not v:
            raise CliError(f"environment variable {a.password_env} is empty", 2)
        return v
    if getattr(a, "password", False):
        return _password("Bundle password: ")
    return None


def cmd_export(a) -> int:
    _require_live()
    store = api.get_store()
    v = api.pick_version(store, a.name, a.hash)
    out = Path(a.out)
    if out.exists():
        raise CliError(f"{out} already exists; choose a new file", 2)
    try:
        blob = api.export_blob(store, v.name, v.hash, include_drafts=a.include_drafts, password=_pw(a))
    except api.Refusal as r:
        _out(f"refused ({r.code}): {r.reason}")
        return 1
    fd = os.open(str(out), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(blob)
    _out(f"exported {v.name} {v.hash[:12]} to {out}")
    return 0


def cmd_import(a) -> int:
    _require_live()
    p = Path(a.file)
    try:
        if p.stat().st_size > api.MAX_IMPORT_BYTES:
            raise CliError("that file is too large to be a tool bundle", 2)
        blob = p.read_bytes()
    except OSError as e:
        raise CliError(f"cannot read {p}: {type(e).__name__}", 2) from e
    try:
        out = api.import_blob(api.get_store(), blob, password=_pw(a), allow_new_version=bool(a.allow_new_version))
        if out.get("code") == "confirm_required":
            want = out["type_to_confirm"]
            if _ask(f"This adds a NEW VERSION of a tool you already have. Type {want} to allow: ").strip() != want:
                _out("cancelled")
                return 1
            out = api.import_blob(api.get_store(), blob, password=_pw(a), allow_new_version=True, add_version_confirm=want)
    except api.Refusal as r:
        _out(f"refused ({r.code}): {r.reason}")
        return 1
    _out(json.dumps(out, indent=2))
    return 0 if out["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m hub forge", description="Owner commands for the Tool Forge.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    p = sub.add_parser("list")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_list)
    p = sub.add_parser("show")
    p.add_argument("name")
    p.add_argument("--hash")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_show)
    p = sub.add_parser("approve", help="read the card, wait 5 s, type the title")
    p.add_argument("name")
    p.add_argument("--hash")
    p.add_argument("--to")
    p.set_defaults(fn=cmd_approve)
    for nm, fn in (("reject", cmd_reject), ("retire", cmd_retire)):
        p = sub.add_parser(nm)
        p.add_argument("name")
        p.add_argument("--hash")
        p.set_defaults(fn=fn)
    p = sub.add_parser("export")
    p.add_argument("name")
    p.add_argument("--hash")
    p.add_argument("--out", required=True)
    p.add_argument("--include-drafts", action="store_true")
    p.add_argument("--password", action="store_true", help="prompt for a password to encrypt the bundle")
    p.add_argument("--password-env", help="name of an environment variable holding the password")
    p.set_defaults(fn=cmd_export)
    p = sub.add_parser("import")
    p.add_argument("file")
    p.add_argument("--password", action="store_true")
    p.add_argument("--password-env")
    p.add_argument("--allow-new-version", action="store_true", help="explicitly add a version to an existing tool (typed confirm)")
    p.set_defaults(fn=cmd_import)
    try:
        a = ap.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2
    try:
        _boot()
        return int(a.fn(a))
    except CliError as e:
        print(str(e), file=sys.stderr)
        return e.code
    except api.Refusal as r:
        print(f"refused ({r.code}): {r.reason}", file=sys.stderr)
        return 1
    except lc.LifecycleError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
