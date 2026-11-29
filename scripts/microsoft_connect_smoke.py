"""Smoke test for the Microsoft 365 connector: sign in with the device-code flow, then read.

    python scripts/microsoft_connect_smoke.py                 # read-only: sign in, show counts + a few items
    python scripts/microsoft_connect_smoke.py --write-test    # ALSO create + delete one clearly labelled test
                                                              # draft and test event (never sends anything)
    python scripts/microsoft_connect_smoke.py --fake          # offline self-check against the built-in fake server

Needs IRIS_MS_CLIENT_ID (python scripts/set_env.py IRIS_MS_CLIENT_ID) and optionally IRIS_MS_AUTHORITY
(common | organizations | consumers | tenant id/domain). See docs/connectors/microsoft.md.
Never prints tokens. --write-test asks you to type 'yes' first.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Load hub/.env (client id / authority) without printing it.
try:
    from dotenv import load_dotenv
    load_dotenv(os.environ.get("IRIS_ENV_FILE") or (ROOT / "hub" / ".env"))
except Exception:  # noqa: BLE001 - dotenv is optional; env vars may already be set
    pass

TEST_LABEL = "[IRIS TEST - safe to delete]"


def say(msg: str = "") -> None:
    print(msg, flush=True)


def build_connector(use_fake: bool):
    from hub.connectors.microsoft.auth import MemorySecrets, MicrosoftAuth
    from hub.connectors.microsoft.connector import MicrosoftConnector
    if not use_fake:
        return MicrosoftConnector(), None
    from tests.fakes.graph_fake import FakeMicrosoft
    fake = FakeMicrosoft()
    for k, v in fake.env().items():
        os.environ[k] = v
    fake.add_message("Welcome to the fake", "it@uni.example", "hello")
    fake.add_event("Fake lecture", datetime.now(timezone.utc) + timedelta(hours=2))
    conn = MicrosoftConnector(auth=MicrosoftAuth(MemorySecrets(), transport=fake.transport), transport=fake.transport)
    return conn, fake


async def run(args: argparse.Namespace) -> int:
    from hub.connectors.microsoft import config
    from hub.connectors.microsoft.auth import MsAuthError
    from hub.connectors.microsoft.graph import GraphError
    from hub.connectors.microsoft.tools import DISPATCH

    if args.authority:
        os.environ[config.ENV_AUTHORITY] = args.authority
    conn, fake = build_connector(args.fake)
    caps = ["mail_read", "calendar_read", "files_read", "tasks"]
    if args.write_test:
        caps += ["mail_write", "calendar_write"]
    say(f"Authority: {config.authority()}   Capabilities: {', '.join(caps)}")
    try:
        flow = await conn.begin_connect(caps)
    except MsAuthError as e:
        say(f"FAILED to start sign-in [{e.kind}]: {e.message}")
        return 2
    say("")
    say(f"  1. Open  {flow.verification_uri}")
    say(f"  2. Enter {flow.user_code}")
    say("  3. Sign in and approve the permissions. Waiting...")
    sleep = (lambda _s: asyncio.sleep(0)) if args.fake else asyncio.sleep
    try:
        info = await conn.finish_connect(flow, sleep=sleep)
    except MsAuthError as e:
        say(f"FAILED [{e.kind}]: {e.message}")
        return 2
    say(f"Signed in as {info.get('account') or '(unknown)'}; granted: {', '.join(info['scopes'])}")

    ok = True

    async def step(name: str, tool: str, targs: dict, show) -> dict:
        nonlocal ok
        r = await DISPATCH[tool](targs, conn)
        if r.get("ok"):
            say(f"  OK   {name}: {show(r)}")
        else:
            ok = False
            say(f"  FAIL {name}: {r.get('error')}")
        return r

    say("\nRead-only checks")
    m = await step("mail", "ms_mail_search", {"top": 3},
                   lambda r: f"{r['count']} recent: " + "; ".join(x["subject"][:40] for x in r["messages"]))
    await step("calendar", "ms_cal_list", {"days": 7, "top": 3},
               lambda r: f"{r['count']} in the next 7 days: " + "; ".join(e["subject"][:40] for e in r["events"]))
    await step("to do", "ms_todo_lists", {}, lambda r: f"{len(r['lists'])} lists")
    await step("onedrive", "ms_drive_list", {"top": 3}, lambda r: f"{len(r['items'])} items at the root")
    del m

    if args.write_test:
        say("\nWrite test: creates then deletes ONE draft and ONE calendar event, both labelled "
            f"'{TEST_LABEL}'. Nothing is sent; no attendees.")
        if not args.yes and input("Type 'yes' to continue: ").strip().lower() != "yes":
            say("Skipped.")
        else:
            d = await step("create draft", "ms_mail_draft",
                           {"subject": f"{TEST_LABEL} draft", "body": "Created by scripts/microsoft_connect_smoke.py"},
                           lambda r: "saved, not sent")
            if d.get("ok") and d.get("id"):
                try:
                    await conn.graph.delete(f"/me/messages/{d['id']}")
                    say("  OK   delete draft: removed")
                except GraphError as e:
                    ok = False
                    say(f"  FAIL delete draft: {e.message}")
            start = (datetime.now(timezone.utc) + timedelta(days=30)).replace(minute=0, second=0, microsecond=0)
            e = await step("create event", "ms_cal_create",
                           {"subject": f"{TEST_LABEL} event", "start": start.isoformat(),
                            "end": (start + timedelta(minutes=30)).isoformat()}, lambda r: "created (no attendees)")
            if e.get("ok") and e.get("id"):
                try:
                    await conn.graph.delete(f"/me/events/{e['id']}")
                    say("  OK   delete event: removed")
                except GraphError as err:
                    ok = False
                    say(f"  FAIL delete event: {err.message}")
    if fake is not None and args.write_test:
        assert fake.sent_mail == [], "smoke must never send"
    say("\nAll checks passed." if ok else "\nSome checks failed (see above).")
    if not args.keep and not args.fake:
        say("(Sign-in kept so the hub can use it. Run with --disconnect to forget it.)")
    if args.disconnect:
        say((await conn.disconnect())["note"])
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--write-test", action="store_true", help="create+delete a labelled test draft and event")
    ap.add_argument("--yes", action="store_true", help="skip the confirmation prompt for --write-test")
    ap.add_argument("--authority", help="common | organizations | consumers | tenant id/domain")
    ap.add_argument("--fake", action="store_true", help="use the built-in fake Entra/Graph (offline self-check)")
    ap.add_argument("--keep", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--disconnect", action="store_true", help="forget the sign-in afterwards")
    return asyncio.run(run(ap.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
