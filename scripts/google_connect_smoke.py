"""Check the Google connector end to end.

  python scripts/google_connect_smoke.py                    read-only checks against your real account
  python scripts/google_connect_smoke.py --connect          sign in first (browser on this machine)
  python scripts/google_connect_smoke.py --connect --paste  sign in from another device (paste the 127.0.0.1 URL)
  python scripts/google_connect_smoke.py --enable gmail_read tasks_write   add capabilities (incremental consent)
  python scripts/google_connect_smoke.py --write-test       ALSO creates then deletes a labelled test event and a
                                                            test draft. Never sends anything.
  python scripts/google_connect_smoke.py --fake             run everything against a local fake Google (no account)
  python scripts/google_connect_smoke.py --disconnect       revoke at Google and forget the sign-in

Mail and file contents are never printed, only counts.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import tempfile
import threading
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402

from hub.connectors.google import config as cfg  # noqa: E402
from hub.connectors.google import tools  # noqa: E402
from hub.connectors.google.account import GoogleAccount  # noqa: E402
from hub.connectors.google.errors import GoogleConnectorError  # noqa: E402

LABEL = "[IRIS TEST - safe to delete]"
DEFAULT_CAPS = ["calendar_read", "tasks_read", "gmail_read", "drive_read"]
WRITE_CAPS = ["calendar_write", "gmail_draft"]
SETUP_HELP = "See docs/connectors/google.md (Google Cloud project, OAuth consent screen, Desktop OAuth client)."


class Report:
    def __init__(self) -> None:
        self.rows: list[tuple[str, bool, str]] = []

    def add(self, name: str, ok: bool, detail: str = "") -> None:
        self.rows.append((name, ok, detail))
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""))

    @property
    def failed(self) -> int:
        return sum(1 for _, ok, _ in self.rows if not ok)


def call(acct, tool, **args):
    return asyncio.run(tools.call(tool, args, acct))


def connect(acct: GoogleAccount, caps: list[str], paste: bool, fake_browser: bool) -> None:
    sess = acct.begin_connect(caps, listen=not paste)
    if fake_browser:
        threading.Thread(target=lambda: httpx.get(sess.url, follow_redirects=True, timeout=10), daemon=True).start()
    elif paste:
        print("\nOpen this address in any browser, approve access, then copy the FULL address of the page you land on\n"
              "(it starts with http://127.0.0.1 and will say 'unable to connect'; that is expected):\n\n" + sess.url + "\n")
        pasted = input("Paste it here: ").strip()
        print("Connected as", acct.finish_paste(pasted).get("account") or "your account")
        return
    else:
        print("Opening your browser to approve access. If nothing opens, use this address:\n\n" + sess.url + "\n")
        webbrowser.open(sess.url)
    res = acct.finish_loopback(sess, timeout=300)
    print("Connected as", res.get("account") or "your account", "| capabilities:", ", ".join(res["capabilities"]))
    if res["missing_scopes"]:
        print("Not granted (you unticked them):", ", ".join(res["missing_scopes"]))


def read_checks(acct: GoogleAccount, rep: Report) -> None:
    caps = set(acct.capabilities())
    st = acct.status()
    rep.add("connection state", st["state"] in ("healthy", "expiring_soon"),
            f"{st['state']}, account {st['account'] or '?'}, expires in {st['expires_in_days']} days")
    checks = [("calendar_read", "gcal_search_events", {"days": 7}, "events"),
              ("tasks_read", "gtasks_list", {}, "tasks"),
              ("gmail_read", "gmail_search", {"query": "newer_than:7d", "max": 3}, "messages"),
              ("drive_read", "gdrive_search", {"max": 3}, "files")]
    for cap, tool, args, key in checks:
        if cap not in caps:
            print(f"  [skip] {tool}: capability '{cap}' not granted")
            continue
        r = call(acct, tool, **args)
        rep.add(tool, bool(r.get("ok")), f"{len(r.get(key, []))} {key}" if r.get("ok") else r.get("error", "failed"))


def write_checks(acct: GoogleAccount, rep: Report) -> None:
    caps = set(acct.capabilities())
    if "calendar_write" in caps:
        start = (datetime.now(timezone.utc) + timedelta(days=30)).replace(hour=3, minute=0, second=0, microsecond=0)
        r = call(acct, "gcal_create_event", title=LABEL, start=start.isoformat(), duration_minutes=15,
                 description="Created by IRIS google_connect_smoke.py and deleted right after.")
        rep.add("create test event (no guests, nobody notified)", bool(r.get("ok")), r.get("error", ""))
        if r.get("ok"):
            d = call(acct, "gcal_delete_event", event_id=r["event"]["id"])
            rep.add("delete test event", bool(d.get("ok")), d.get("error", "") or "deleted")
    else:
        print("  [skip] calendar write test: capability 'calendar_write' not granted (use --enable calendar_write)")
    if "gmail_draft" in caps:
        r = call(acct, "gmail_create_draft", subject=LABEL, body="IRIS smoke test draft. It was NOT sent.")
        rep.add("create test draft (not sent)", bool(r.get("ok")), r.get("error", ""))
        if r.get("ok"):
            try:
                acct.request("gmail", "DELETE", f"/users/me/drafts/{r['draft_id']}", capability="gmail_draft")
                rep.add("delete test draft", True, "deleted")
            except GoogleConnectorError as e:
                rep.add("delete test draft", False, f"{e} (delete '{LABEL}' from Gmail Drafts by hand)")
    else:
        print("  [skip] draft test: capability 'gmail_draft' not granted (use --enable gmail_draft)")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--connect", action="store_true")
    ap.add_argument("--paste", action="store_true", help="paste-back sign-in (browser on another device)")
    ap.add_argument("--enable", nargs="+", metavar="CAP", help="request more capabilities: " + ", ".join(cfg.CAPABILITIES))
    ap.add_argument("--write-test", action="store_true")
    ap.add_argument("--disconnect", action="store_true")
    ap.add_argument("--fake", action="store_true", help="use a local fake Google (no real account)")
    a = ap.parse_args()

    shutdown = None
    if a.fake:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from tests.fakes.google_env import write_client_secret
        from tests.fakes.google_fake import FakeGoogle
        from hub.connectors.google.store import FileSecretStore
        fake = FakeGoogle()
        base, shutdown = fake.serve()
        tmp = Path(tempfile.mkdtemp(prefix="iris-google-fake-"))
        write_client_secret(tmp, fake)
        fake.add_event("Fake standup", datetime.now(timezone.utc) + timedelta(hours=2))
        acct = GoogleAccount(tmp, store=FileSecretStore(tmp / "secrets.json"), endpoints=cfg.Endpoints.for_base(base))
        a.connect = True
        a.write_test = True
        print(f"Using a fake Google at {base} (no network, no account).")
    else:
        acct = GoogleAccount()
    rep = Report()
    try:
        if not acct.is_configured():
            print(f"client_secret.json not found at {acct.client_secret_path}\n{SETUP_HELP}")
            return 2
        if a.disconnect:
            r = acct.disconnect()
            print("Disconnected." + (" Revoked at Google." if r["revoked"] else " " + r["note"]))
            return 0
        wanted = list(a.enable or [])
        if a.write_test:
            wanted += [c for c in WRITE_CAPS if c not in wanted]
        if a.connect or wanted or not acct.is_connected():
            if not (a.connect or wanted):
                print("Not connected yet. Re-run with --connect (add --paste if your browser is on another device).")
                return 2
            connect(acct, DEFAULT_CAPS + [c for c in wanted if c not in DEFAULT_CAPS], a.paste, fake_browser=a.fake)
        print("\nRead-only checks:")
        read_checks(acct, rep)
        if a.write_test:
            print("\nWrite test (creates and deletes labelled items; never sends):")
            write_checks(acct, rep)
        print(f"\n{len(rep.rows) - rep.failed}/{len(rep.rows)} checks passed.")
        return 1 if rep.failed else 0
    except GoogleConnectorError as e:
        print("FAILED:", e)
        return 1
    finally:
        acct.close()
        if shutdown:
            shutdown()


if __name__ == "__main__":
    sys.exit(main())
