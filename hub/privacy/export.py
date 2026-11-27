"""Export-all: one zip with a JSON file per owner table plus a manifest. Built in memory and handed back; nothing
is written to disk unless the caller passes ``dest``. Excludes settings, connector config, OAuth grants/tokens
and anything else that is not the owner's own data (see ``inventory.OWNER_TABLES``).
"""
from __future__ import annotations

import io
import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from hub import memory
from hub.privacy import inventory


def build_zip(dest: Path | None = None) -> bytes:
    """The export as zip bytes; also written (owner-only permissions) to ``dest`` when given."""
    buf = io.BytesIO()
    counts: dict[str, int] = {}
    conn = memory._connect()
    try:
        names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for name in names:
                if name not in inventory.OWNER_TABLES:
                    continue
                rows = [dict(r) for r in conn.execute(f'SELECT * FROM "{name}"').fetchall()]
                counts[name] = len(rows)
                z.writestr(f"{name}.json", json.dumps(rows, ensure_ascii=False, indent=1, default=str))
            z.writestr("manifest.json", json.dumps({
                "exported_at": datetime.now(timezone.utc).isoformat(), "tables": counts,
                "note": "Your own IRIS data. Settings, connector credentials and OAuth tokens are not included."},
                indent=1))
    finally:
        conn.close()
    data = buf.getvalue()
    if dest is not None:
        from hub import paths
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        paths.restrict_to_owner(dest)
    return data
