#!/usr/bin/env python3
"""Same as `python -m hub kill` (pause autonomy + proactive + connectors; hub keeps running). See hub/kill.py."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from hub.kill import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
