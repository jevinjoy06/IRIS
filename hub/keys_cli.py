"""``python -m hub keys show | rotate [--yes] [--revoke-all]``: the hub identity signing key (hub/hub_key.py).

Works with the hub stopped. Rotating is deliberate and loud: every paired device pinned the old public key.
"""
from __future__ import annotations

import argparse

ROTATE_WARNING = """Rotating the hub signing key
  - New fingerprint replaces {old}. The old key file is kept as hub_signing.key.bak-* (owner-only).
  - RESTART the hub so it signs with the new key (a running hub keeps the old one until then).
  - Every already-paired device pinned the OLD key. At its next connection it will refuse with "HUB KEY CHANGED" and show
    how to re-pair; nothing breaks silently, and nothing is trusted automatically.
  - Re-pair each device: Settings > Devices & access > Pair a device, then `python clients/laptop/main.py --pair` on it
    (it will ask you to type RE-PIN because the key changed; check the new fingerprint matches the one on the hub first).
  - Existing grants stay valid on the hub until revoked. If you rotated because the key may have leaked, also run
    `python -m hub auth revoke all` (or pass --revoke-all) and re-pair everything.
"""


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python -m hub keys", description="The hub identity signing key")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("show", help="print the public key fingerprint (never the private key)")
    rot = sub.add_parser("rotate", help="replace the signing key (paired devices must re-pair)")
    rot.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    rot.add_argument("--revoke-all", action="store_true", help="also revoke every paired device grant")
    args = ap.parse_args(argv)
    from hub import hub_key
    if args.cmd == "show":
        print(hub_key.fingerprint(hub_key.public_b64()))
        return 0
    try:
        current = hub_key.fingerprint(hub_key.public_b64()) if hub_key.key_file().exists() else "(none yet)"
    except Exception as exc:  # noqa: BLE001
        print(f"cannot read the current key: {exc}")
        return 1
    print(ROTATE_WARNING.format(old=current))
    if not args.yes:
        if input("Type ROTATE to continue: ").strip() != "ROTATE":
            print("cancelled; nothing changed")
            return 1
    old_fp, new_fp = hub_key.rotate()
    print(f"rotated: {old_fp} -> {new_fp}. Restart the hub now.")
    if args.revoke_all:
        from hub.oauth import service
        ids = service.revoke_all("hub_key_rotated")
        print(f"revoked {len(ids)} grant(s); re-pair every device.")
    return 0
