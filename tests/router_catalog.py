"""Full static tool catalog for the router tests (every built-in + connector tool; not a test module)."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))


def catalog() -> list[dict]:
    """Every tool definition the model could ever be offered (Labs/Google gating ignored), minus model-hidden ones."""
    import tempfile
    from hub import memory
    memory._DB_PATH = Path(tempfile.mkdtemp(prefix="iris-router-")) / "router.db"
    memory.init_db()
    import tools_inventory as ti
    ti.rows()                       # runs connector discovery
    from hub.connectors.registry import registry as conn
    from hub.tools import registry
    defs: dict[str, dict] = {}
    for d in ti._all_definitions(conn):
        defs[d["function"]["name"]] = d
    for name, (_c, spec) in conn._index().items():
        defs.setdefault(name, {"type": "function", "function": {
            "name": name, "description": spec.description, "parameters": spec.parameters}})
    for h in registry.MODEL_HIDDEN_TOOLS:
        defs.pop(h, None)
    return list(defs.values())
