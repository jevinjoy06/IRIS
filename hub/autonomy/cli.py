"""``python -m hub autonomy pause|resume|status|audit verify|audit tail`` (works with the hub down).

Writes the ``autonomy_paused`` setting directly in the hub database (the hub re-reads settings on every call, so a
running hub honours it within its next decision) and appends an audit row. Exit codes: 0 ok, 1 audit chain broken,
2 usage error.
"""
from __future__ import annotations

import argparse
import json
import sys

from hub import memory
from hub.autonomy import audit, killswitch


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m hub autonomy", description="Autonomy kill switch and audit log.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_pause = sub.add_parser("pause", help="pause all autonomous work")
    p_pause.add_argument("--reason", default="cli")
    p_resume = sub.add_parser("resume", help="resume autonomous work")
    p_resume.add_argument("--reason", default="cli")
    sub.add_parser("status", help="show whether autonomy is paused")
    p_audit = sub.add_parser("audit", help="audit log tools")
    p_audit.add_argument("what", choices=["verify", "tail"])
    p_audit.add_argument("-n", type=int, default=20)
    try:
        args = ap.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2
    memory.init_db()
    if args.cmd == "pause":
        print(json.dumps(killswitch.pause("user", args.reason, source="cli")))
    elif args.cmd == "resume":
        st = killswitch.resume("user", args.reason, source="cli")
        print(json.dumps(st))
        if st["by_env"]:
            print("note: IRIS_AUTONOMY=0 is set in the environment; autonomy stays paused until it is removed.",
                  file=sys.stderr)
    elif args.cmd == "status":
        print(json.dumps(killswitch.status()))
    elif args.what == "verify":
        res = audit.verify()
        print(json.dumps(res.as_dict()))
        return 0 if res.ok else 1
    else:
        for row in reversed(audit.recent(args.n)):
            print(f"{row['seq']:>6} {row['ts']} {row['actor']:<6} {row['action']} {row['object_type']}:{row['object_id']}"
                  f" {row['decision']}".rstrip())
    return 0


if __name__ == "__main__":
    sys.exit(main())
