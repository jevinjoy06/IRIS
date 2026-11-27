"""``checkpoint_list`` / ``checkpoint_rollback`` (chunk C4, WIRED in integ/batch-6; the notes below are the original plan).

Wiring as built: the family is listed through ``extra.py`` (``TOOL_DEFINITIONS``) and dispatched by an explicit branch in
``registry._async_dispatch`` (never ``extra.dispatch``). ``attended`` is derived from the gate's APPROVAL RECORD
(``risk.approval_record()``: an on-screen answer, not a scope/grant/plan/confirmer/voice approval), never from tool
args. The approval card is ``summarize()``: the preview of the chosen checkpoint id (and paths), and the rollback runs
against the ``preview_hash`` taken when that card was built (``prepare``), so the owner approves what they saw.
Original integration notes:

* ``hub/tools/extra.py`` FAMILIES-APPEND: add ``("checkpoint_tools", checkpoint_tools.TOOLS, checkpoint_tools.run)``
  (same shape as the other families; ``run(name, args, *, attended=False)`` is sync-safe, call via ``to_thread``).
* ``hub/agent/risk.py``: ``checkpoint_list`` in ``READ_ONLY_TOOLS`` and ``TAINT_POLICY`` read-only (result is
  ``untrusted`` source ``file``: it carries file names); ``checkpoint_rollback`` in ``GATED_BY_DESIGN`` and
  ``_STATIC_ASSESS['checkpoint_rollback'] = ("destructive", "puts N files back as they were before the task; changes
  made since are skipped")``; ``risk`` is destructive so it asks every time, taint or not.
* ``hub/autonomy/domains.py``: ``checkpoint_list`` -> ``observe``, ``checkpoint_rollback`` -> ``files_user`` (the
  destructive override makes it always-confirm: never grant- or plan-covered); ``egress.py``: both ``local``.
* ``hub/pending_confirmations.py``: ``checkpoint_rollback`` is in ``_NEVER_APPROVE_VIA`` voice (screen only).
* plan validation (P1/P3): ``checkpoint_rollback`` is forbidden in a plan.
* ``hub/tools/registry.py`` (after P3's override line): in ``_async_dispatch`` right before the dispatch branch
  ``tok = await asyncio.to_thread(capture.before, tool_name, tool_input, scope.task_id, origin_device_id)``
  with ``scope = risk_gate.current_scope()``; after the result ``await asyncio.to_thread(capture.after, tok, result)``;
  for ``checkpoint_rollback`` pass ``attended=True`` only when the call came through an on-screen approval
  (never from a parked or unattended approval).
* ``hub/autonomy/undo.py``: ``register_inverse("file_write", ...)`` and ``("docs_write", ...)`` with the inverse
  ``{"tool": "checkpoint_rollback", "args": {"checkpoint_id": <task's>, "paths": [<path>]}, "window_min": 1440}``,
  only when ``store.by_task(task_id)`` has an entry for that path with a blob or ``existed=0``.
* ``hub/autonomy/runtime.py``: ``COMPONENTS.append(store.COMPONENT)`` (one line, after W2).
* ``hub/agent/runner.py`` ``run_task`` ``finally``: ``block = store.close(task_id)``; when not None attach it as the
  final message's ``checkpoint`` block ``{id, files, uncovered}``.
"""
from __future__ import annotations

import json

from hub.checkpoints import rollback, store

TOOLS = [
    {"type": "function", "function": {
        "name": "checkpoint_list",
        "description": "Recent file snapshots IRIS took before changing files (one per task): when, how many files, "
                       "what is not covered, whether it can still be rolled back.",
        "parameters": {"type": "object", "properties": {"limit": {"type": "integer"}, "id": {"type": "string"}}}}},
    {"type": "function", "function": {
        "name": "checkpoint_rollback",
        "description": "Put files back the way they were before a task (or only some paths). ALWAYS shows the user a "
                       "preview and asks on screen. Created files go to the Recycle Bin; files changed since are "
                       "skipped unless the user ticks them.",
        "parameters": {"type": "object", "required": ["checkpoint_id"], "properties": {
            "checkpoint_id": {"type": "string"},
            "paths": {"type": "array", "items": {"type": "string"}, "maxItems": 200}}}}},
]


TOOL_DEFINITIONS = TOOLS
CHECKPOINT_TOOL_NAMES = frozenset(d["function"]["name"] for d in TOOLS)


def _abs_paths(paths) -> "list[str] | None":
    """Model-typed paths resolved the way the file tools resolve them (relative to the sandbox root, not the process
    cwd), so ``paths: ["b.txt"]`` names the file the write touched. A path outside the sandbox is an error."""
    if not paths:
        return None
    from hub.tools import file_system
    out = []
    for x in paths:
        try:
            out.append(str(file_system._safe_path(str(x).strip())))
        except Exception as e:  # noqa: BLE001 - the sandbox refuses it
            raise rollback.RollbackError("a path is outside the folders IRIS may use") from e
    return out


def _chosen_rows(args: dict) -> tuple[dict, list[dict]]:
    pv = rollback.preview(str(args.get("checkpoint_id") or ""))
    paths = _abs_paths(args.get("paths"))
    if paths:
        want = {store.path_key(x) for x in paths}
        return pv, [r for r in pv["rows"] if r["path_key"] in want]
    return pv, pv["rows"]


def prepare(args: dict) -> tuple[str | None, str | None]:
    """``(error, preview_hash)`` for a rollback about to be asked about. A snapshot that cannot be previewed (unknown,
    expired, bad id, bad paths) is refused BEFORE a card is shown: nobody approves a rollback they cannot see."""
    a = args if isinstance(args, dict) else {}
    paths = a.get("paths")
    if paths is not None and not (isinstance(paths, list) and all(isinstance(x, str) for x in paths)):
        return "paths must be a list of strings", None
    try:
        pv, _rows = _chosen_rows(a)
    except (rollback.RollbackError, store.StoreError) as e:
        return rollback.clean_name(e, 200), None
    return None, pv["preview_hash"]


def summarize(args: dict) -> str:
    """The approval card text: what rolling back checkpoint ``checkpoint_id`` (and ``paths``) will do, row by row."""
    a = args if isinstance(args, dict) else {}
    try:
        pv, rows = _chosen_rows(a)
    except (rollback.RollbackError, store.StoreError) as e:
        return f"roll back snapshot {rollback.clean_name(a.get('checkpoint_id'), 40)} (cannot preview: {rollback.clean_name(e, 120)})"
    cp = pv["checkpoint"]
    lines = [f"roll back snapshot {cp['id']} ({cp['entries']} files, taken {cp['created_at']})"
             + (f" - only {len(rows)} of its files" if a.get("paths") else "")]
    lines.extend(f"  [{r['action']}] {r['display']} - {r['detail']}" for r in rows)
    if not rows:
        lines.append("  (nothing would change)")
    lines.extend(f"  not covered: {n}" for n in pv["not_covered"])
    lines.append("Changes made since are skipped. Created files go to the Recycle Bin.")
    return "\n".join(lines)


def _list(args: dict) -> dict:
    if args.get("id"):
        pv = rollback.preview(str(args["id"]))
        return {"ok": True, "checkpoint": pv["checkpoint"], "rows": [{k: v for k, v in r.items() if k != "path_key"} for r in pv["rows"]], "not_covered": pv["not_covered"],
                "untrusted": True, "untrusted_source": "file"}
    try:
        limit = int(args.get("limit") or 10)
    except (TypeError, ValueError):
        limit = 10
    rows = [{k: r[k] for k in ("id", "status", "created_at", "expires_at", "entries", "uncovered", "pinned")}
            for r in store.list_checkpoints(limit)]
    return {"ok": True, "checkpoints": rows, "untrusted": True, "untrusted_source": "file"}


def run(name: str, args: dict, *, attended: bool = False, preview_hash: str | None = None) -> dict:
    a = args if isinstance(args, dict) else {}
    try:
        if name == "checkpoint_list":
            return _list(a)
        if name == "checkpoint_rollback":
            if attended is not True:
                return {"ok": False, "error": "a rollback needs you on screen; it cannot run unattended"}
            paths = a.get("paths")
            if paths is not None and not (isinstance(paths, list) and all(isinstance(x, str) for x in paths)):
                return {"ok": False, "error": "paths must be a list of strings"}
            res = rollback.run(str(a.get("checkpoint_id") or ""), _abs_paths(paths), attended=True,
                               preview_hash=preview_hash)
            return {"ok": True, **json.loads(json.dumps(res, default=str)), "untrusted": True,
                    "untrusted_source": "file"}
    except (rollback.RollbackError, store.StoreError) as e:
        return {"ok": False, "error": rollback.clean_name(e, 200)}
    return {"ok": False, "error": f"unknown tool '{name}'"}
