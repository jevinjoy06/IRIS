"""``python -m hub auth ...``: owner recovery and grant management. Works with the hub DOWN.

    python -m hub auth status
    python -m hub auth list [--all]
    python -m hub auth revoke <grant-id-prefix | all>
    python -m hub auth reset-owner [--yes]     # revoke every grant, rotate the signing secret
    python -m hub auth rotate-secret           # invalidate all access tokens and owner sessions

It talks to SQLite and the secret file directly, so it needs shell access to the hub machine
and nothing else: that access is the root of trust (IRIS_TOKEN in hub/.env lives there too).
Secrets are never printed.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path


def _load_env() -> None:
    try:
        from dotenv import load_dotenv
        load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False)
    except ImportError:  # python-dotenv is a hub dependency, but the CLI must still work without it
        pass


def _fmt(ts) -> str:
    return "never" if not ts else time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def main(argv: list[str] | None = None) -> int:
    _load_env()
    from hub.oauth import service, store, tokens

    ap = argparse.ArgumentParser(prog="python -m hub auth", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    ls = sub.add_parser("list")
    ls.add_argument("--all", action="store_true", help="include revoked grants")
    rv = sub.add_parser("revoke")
    rv.add_argument("grant", help="grant id (or unique prefix), or 'all'")
    ro = sub.add_parser("reset-owner")
    ro.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    sub.add_parser("rotate-secret")
    args = ap.parse_args(argv)

    if args.cmd == "status":
        from hub import api_auth
        owner = store.get_owner_id()
        print(f"auth mode     : {api_auth.auth_mode()}")
        print(f"owner id      : {owner[:8]}")
        print(f"active grants : {service.count_active_grants()}")
        print(f"secret file   : {tokens.secret_path()} ({'present' if tokens.secret_path().exists() else 'missing'})")
        print(f"IRIS_TOKEN    : {'set' if os.environ.get('IRIS_TOKEN') else 'not set'}")
        return 0
    if args.cmd == "list":
        for g in service.list_grants(args.all):
            state = "revoked" if g["revoked"] else "active"
            print(f"{g['id'][:8]}  {g['kind']:<6} {g['scope']:<13} {state:<8} seen {_fmt(g['last_seen']):<17} {g['name']}")
        return 0
    if args.cmd == "revoke":
        if args.grant == "all":
            ids = service.revoke_all("cli_revoke_all")
            print(f"revoked {len(ids)} grant(s)")
            return 0
        matches = [g for g in service.list_grants(False) if g["id"].startswith(args.grant)]
        if len(matches) != 1:
            print(f"{len(matches)} active grants match {args.grant!r}; give a longer prefix", file=sys.stderr)
            return 1
        service.revoke_grant(matches[0]["id"], "cli_revoked")
        print(f"revoked {matches[0]['name']} ({matches[0]['id'][:8]})")
        return 0
    if args.cmd == "rotate-secret":
        tokens.rotate_secret()
        print("signing secret rotated: all access tokens and owner sessions are now invalid "
              "(devices refresh automatically; refresh tokens are unaffected)")
        return 0
    if args.cmd == "reset-owner":
        if not args.yes:
            n = service.count_active_grants()
            if input(f"This revokes all {n} grant(s) and rotates the signing secret. Type 'yes' to continue: ") != "yes":
                print("aborted")
                return 1
        store.get_owner_id()  # make sure an owner exists
        ids = service.revoke_all("owner_reset")
        tokens.rotate_secret()
        print(f"revoked {len(ids)} grant(s); signing secret rotated; owner ready.")
        print("Next: if you are locked out of remote access, set IRIS_AUTH_MODE=hybrid in hub/.env and restart the hub;")
        print("the IRIS_TOKEN in hub/.env still signs you in on this machine (loopback) and on the approval page.")
        print("Then re-pair each device: python scripts/setup.py --client-only --oauth")
        return 0
    return 2
