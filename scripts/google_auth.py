"""Sign IRIS in to Google (thin wrapper over the Google connector).

Usage: python scripts/google_auth.py [--paste] [--enable CAP ...]

Default capabilities are read-only (calendar, tasks, mail, Drive). Add write abilities with
``--enable calendar_write gmail_draft ...``. The token goes to the hub's secret store, not a file.
Full guide: docs/connectors/google.md
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import google_connect_smoke  # noqa: E402

if __name__ == "__main__":
    sys.argv = [sys.argv[0], "--connect", *sys.argv[1:]]
    sys.exit(google_connect_smoke.main())
