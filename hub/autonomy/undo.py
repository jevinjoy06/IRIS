"""Undo window (autonomy v2, R16, design 5.13; threat T15): reverse the last reversible action IRIS took.

    capture(call)              the journal's ``ctx["inverse"]`` adapter: pre-state + inverse call, taken BEFORE dispatch
    status(row)                undoable | undone | too_late | irreversible | no_inverse | not_done
    await run(row_id=None, ...)  undo one journal row (default: the latest completed one on this device)

Rules that carry the safety argument:
  * T15: always-confirm actions (destructive / outbound / spend / home_security / protected paths) have NO inverse. They are
    never undoable, and the answer says so ("I can't undo a sent email").
  * The inverse is an ordinary call run as a USER-ATTENDED call through ``gate.decide`` and, when the gate says ASK, through
    the same confirmation card and ``approvals`` (request -> decide -> consume) as any other action, so it can still ask,
    and it is journalled. It is not special-cased and it cannot be sent to the gate as anything but attended-user.
  * A voice-origin undo carries low taint: anything outside the ``notify`` / ``desktop`` domains asks first, so TV audio
    saying "undo that" cannot reverse a file operation silently.
  * Idempotent: ``journal.record_undo`` moves ``done -> undone`` once; a second request answers "already undone" and
    runs nothing. A concurrent second request is refused while the first is in flight.
  * Inverses are derived from the call's own arguments plus a pre-state read; nothing is stored that the call did not
    already carry (clipboard contents are deliberately NOT captured: they may be secrets).
  * Messages are fixed templates; tool arguments and results are never echoed (they can carry hostile text).

Window: ``undo_window_min`` (10 min); file operations carry ``window_min`` 1440 (24 h) in their inverse, which
``journal.finish`` honours. Time is ``hub.clock``.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping

from hub import clock as hub_clock
from hub.autonomy import approvals, explain, gate, journal

from hub.persona import lines
log = logging.getLogger("iris.autonomy.undo")

FILE_WINDOW_MIN = 1440
LOOKBACK_H = 24
VOICE_FREE_DOMAINS = frozenset({"notify", "desktop"})
_PLAIN_APP = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._+-]{0,39}")
_RESULT_REF = re.compile(r"\$result\.([A-Za-z0-9_]{1,30})")

INVERSES: dict[str, Callable[[dict, "str | None"], "dict | None"]] = {}
STATE_READERS: dict[str, Callable[[dict, "str | None"], "dict | None"]] = {}
_inflight: set[int] = set()

# what a refusal calls an irreversible action ("I can't undo a sent email")
_IRREVERSIBLE_NAME = {"mail_send": "a sent email", "gmail_send": "a sent email", "gmail_reply": "a sent reply",
                      "mail_batch_send": "sent emails", "file_delete": "a deleted file", "gmail_trash": "a trashed email",
                      "http_request": "a web request", "power_action": "a power action"}


def register_inverse(tool: str, fn: Callable | None) -> None:
    if fn is None:
        INVERSES.pop(tool, None)
    else:
        INVERSES[tool] = fn


def register_state_reader(tool: str, fn: Callable | None) -> None:
    """A hub-side read of the state a call is about to change (volume level, a device setting)."""
    if fn is None:
        STATE_READERS.pop(tool, None)
    else:
        STATE_READERS[tool] = fn


def _now() -> datetime:
    return hub_clock.get().now().astimezone(timezone.utc)


def _ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


# ----------------------------------------------------------------------------------------------------- inverses

def _fileops():
    from hub.tools import fileops
    return fileops


def _inv_file_move(args: dict, device: str | None) -> dict | None:
    fo = _fileops()
    src = fo.literal_path(args.get("source"), "source")
    dest = fo._resolve(args.get("destination"), "destination", must_exist=False)
    if dest.is_dir():
        dest = dest / src.name
    if os.path.lexists(dest):
        return None                      # the move would fail (it never overwrites); nothing to capture
    return {"pre_state": {"from": str(src), "to": str(dest)},
            "inverse": {"tool": "file_move", "args": {"source": str(dest), "destination": str(src)},
                        "window_min": FILE_WINDOW_MIN}}


def _inv_file_rename(args: dict, device: str | None) -> dict | None:
    fo = _fileops()
    src = fo.literal_path(args.get("path"))
    name = str(args.get("new_name") or "").strip()
    if not name:
        return None
    dest = src.with_name(name)
    return {"pre_state": {"from": str(src), "to": str(dest)},
            "inverse": {"tool": "file_rename", "args": {"path": str(dest), "new_name": src.name},
                        "window_min": FILE_WINDOW_MIN}}


def _inv_file_copy(args: dict, device: str | None) -> dict | None:
    fo = _fileops()
    src = fo._resolve(args.get("source"), "source")
    dest = fo._resolve(args.get("destination"), "destination", must_exist=False)
    if dest.is_dir():
        dest = dest / src.name
    if os.path.lexists(dest):
        return None                      # never delete something that existed before the copy
    try:
        size = src.stat().st_size if src.is_file() else None
    except OSError:
        size = None
    return {"pre_state": {"copy": str(dest), "size": size},
            "inverse": {"tool": "file_delete", "args": {"path": str(dest)}, "window_min": FILE_WINDOW_MIN}}


def _inv_window_action(args: dict, device: str | None) -> dict | None:
    back = {"minimize": "restore", "maximize": "restore", "restore": "minimize"}.get(str(args.get("action")))
    if back is None or not args.get("title"):        # 'close' has no inverse
        return None
    inv = {"title": args["title"], "action": back}
    if args.get("target_device"):
        inv["target_device"] = args["target_device"]
    return {"pre_state": {}, "inverse": {"tool": "window_action", "args": inv}}


def _inv_media(args: dict, device: str | None) -> dict | None:
    if args.get("action") != "play_pause":
        return None
    inv = {"action": "play_pause"}
    if args.get("target_device"):
        inv["target_device"] = args["target_device"]
    return {"pre_state": {}, "inverse": {"tool": "media_control", "args": inv}}


def _inv_app_open(args: dict, device: str | None) -> dict | None:
    name = args.get("name")
    if not isinstance(name, str) or len(name.strip()) < 3 or not _PLAIN_APP.fullmatch(name):
        return None        # only a plain app NAME (3+ chars: the close is a title-substring match), never a path or URL
    return {"pre_state": {}, "inverse": {"tool": "window_action", "args": {"title": name, "action": "close"}}}


def _inv_set_setting(args: dict, device: str | None) -> dict | None:
    reader = STATE_READERS.get("set_setting")
    pre = reader(args, device) if reader else None
    old = pre.get("value") if isinstance(pre, Mapping) else None
    if old not in ("on", "off") or old == args.get("value"):
        return None
    inv = {"setting": args.get("setting"), "value": old}
    if args.get("target_device"):
        inv["target_device"] = args["target_device"]
    return {"pre_state": {"value": old}, "inverse": {"tool": "set_setting", "args": inv}}


def _inv_volume(args: dict, device: str | None) -> dict | None:
    reader = STATE_READERS.get("volume")
    pre = reader(args, device) if reader else None
    level = pre.get("level") if isinstance(pre, Mapping) else None
    if not isinstance(level, int) or isinstance(level, bool) or not 0 <= level <= 100:
        return None
    inv = {"action": "set", "level": level}
    if args.get("target_device"):
        inv["target_device"] = args["target_device"]
    return {"pre_state": {"level": level}, "inverse": {"tool": "volume", "args": inv}}


def _inv_alarm_set(args: dict, device: str | None) -> dict | None:
    # the new alarm's id only exists in the result: resolved at undo time from the journal row
    return {"pre_state": {}, "inverse": {"tool": "alarm_cancel", "args": {"id": "$result.id"}}}


for _tool, _fn in {"file_move": _inv_file_move, "file_rename": _inv_file_rename, "file_copy": _inv_file_copy,
                   "window_action": _inv_window_action, "media_control": _inv_media, "app_open": _inv_app_open,
                   "set_setting": _inv_set_setting, "volume": _inv_volume, "alarm_set": _inv_alarm_set}.items():
    INVERSES[_tool] = _fn


def _inv_checkpoint_write(args: dict, device: str | None) -> dict | None:
    """file_write / docs_write (lane C, C4): the inverse is a rollback of just this path from the task's checkpoint. The
    snapshot itself is taken at dispatch (``hub.checkpoints.capture``), so this only needs the task's checkpoint id
    (get-or-create, one per task); if the write never happens the rollback finds nothing for the path and changes
    nothing. The rollback is an ordinary destructive call: it asks on screen with its preview, every time."""
    if args.get("target_device"):
        return None                      # a remote device's files are not snapshotted here
    from hub.agent import risk as risk_gate
    from hub.checkpoints import capture as _cap, store
    scope = risk_gate.current_scope()
    task_id = getattr(scope, "task_id", None)
    path = args.get("path")
    if not task_id or not isinstance(path, str) or not path.strip() or not store.enabled():
        return None
    try:
        target = _cap._resolve_write(path)               # sandbox-valid path only (the same check the tool makes)
    except Exception:  # noqa: BLE001 - the tool will refuse it too: nothing to undo
        return None
    cp = store.open_checkpoint(task_id)
    return {"pre_state": {"checkpoint": cp, "path": str(target)},
            "inverse": {"tool": "checkpoint_rollback", "args": {"checkpoint_id": cp, "paths": [str(target)]},
                        "window_min": FILE_WINDOW_MIN}}


INVERSES["file_write"] = _inv_checkpoint_write
INVERSES["docs_write"] = _inv_checkpoint_write


def capture(call: Mapping | Any) -> dict | None:
    """The journal's inverse adapter. ``None`` means "not undoable", never "do not run"."""
    tool = journal._g(call, "tool")
    args = journal._g(call, "args") or {}
    device = journal._g(call, "device")
    if not isinstance(tool, str) or not isinstance(args, dict):
        return None
    if journal.always_confirm(journal._g(call, "risk"), journal._g(call, "domain"), bool(journal._g(call, "always_confirm", False))):
        return None                      # T15: AC actions are irreversible
    fn = INVERSES.get(tool)
    if fn is None:
        return None
    try:
        out = fn(dict(args), device)
    except Exception:  # noqa: BLE001 - cannot capture a pre-state: the call just is not undoable
        log.debug("inverse capture failed for %s", tool, exc_info=True)
        return None
    if not isinstance(out, dict) or not isinstance(out.get("inverse"), dict):
        return None
    return out


# ------------------------------------------------------------------------------------------------------ status

def status(row: Mapping) -> dict:
    """``{"state", "until"}`` for a journal row (a dict from ``journal.get``)."""
    st = row.get("status")
    if st == "undone":
        return {"state": "undone", "until": None}
    if st != "done":
        return {"state": "not_done", "until": None}
    if journal.always_confirm(row.get("risk"), row.get("domain")) or row.get("approval_id"):   # an approval = AC
        return {"state": "irreversible", "until": None}
    if row.get("inverse") is None:
        return {"state": "no_inverse", "until": None}
    until = row.get("undo_until")
    if not until or until < _ts(_now()):
        return {"state": "too_late", "until": until}
    return {"state": "undoable", "until": until}


def last_candidate(device: str | None = None) -> dict | None:
    """The most recent completed journal row on this device (not an undo's own row) within 24 h."""
    since = _ts(_now() - timedelta(hours=LOOKBACK_H))
    sql = ("SELECT * FROM side_effects WHERE status IN ('done','undone','undo_failed') AND started_at>=? "
           "AND COALESCE(task_id,'') NOT LIKE 'undo:%'")
    params: list[Any] = [since]
    if device:
        sql += " AND (device IS NULL OR device='' OR device=?)"
        params.append(device)
    conn = journal._conn()
    try:
        return journal._row(conn.execute(sql + " ORDER BY id DESC LIMIT 1", params).fetchone())
    finally:
        conn.close()


def _name(row: Mapping) -> str:
    tool = row.get("tool") or ""
    if tool in _IRREVERSIBLE_NAME:
        return _IRREVERSIBLE_NAME[tool]
    safe = explain._safe(explain._TOOL, tool)
    return f"the {safe} action" if safe else "that action"


def _reply(ok: bool, text: str, state: str, row_id: int | None = None) -> dict:
    return {"ok": ok, "text": text, "state": state, "journal_id": row_id}


def _refusal(row: Mapping, st: dict) -> dict:
    state = st["state"]
    rid = row.get("id")
    if state == "undone":
        return _reply(False, "That is already undone.", state, rid)
    if state == "irreversible":
        if row.get("tool") == "file_delete":   # the file went to the Recycle Bin: restorable there, just not by me
            return _reply(False, "I can't restore a deleted file myself, but it went to the Recycle Bin: "
                                 "open the Recycle Bin and choose Restore.", state, rid)
        return _reply(False, f"I can't undo {_name(row)}; that kind of action can't be taken back.", state, rid)
    if state == "too_late":
        return _reply(False, "It's too late to undo that. " + explain.explain(f"journal:{rid}")["text"], state, rid)
    if state == "no_inverse":
        return _reply(False, f"I don't have a way to undo {_name(row)}.", state, rid)
    return _reply(False, "That didn't finish, so there is nothing to undo.", state, rid)


# --------------------------------------------------------------------------------------------------------- run

def _resolve_inverse(row: Mapping) -> tuple[str, dict] | None:
    inv = row.get("inverse")
    if not isinstance(inv, Mapping) or not isinstance(inv.get("tool"), str):
        return None
    args = inv.get("args") if isinstance(inv.get("args"), Mapping) else {}
    result: dict | None = None
    out: dict = {}
    for k, v in args.items():
        m = _RESULT_REF.fullmatch(v) if isinstance(v, str) else None
        if m:
            if result is None:
                try:
                    parsed = json.loads(row.get("result_summary") or "")
                except (json.JSONDecodeError, TypeError):
                    return None
                result = parsed if isinstance(parsed, dict) else {}
            if m.group(1) not in result:
                return None
            v = result[m.group(1)]
        out[k] = v
    return inv["tool"], out


class _UndoFailed(Exception):
    pass


def _once(tool: str, *, screen: bool = False):
    """Answers yes once, to this tool only. ``screen`` says the question was ALREADY approved on screen by the owner
    just before (the undo card), so the registry's own gate may count it as an on-screen approval (checkpoint_rollback)."""
    used = [False]

    async def confirm(request: dict) -> bool:
        if used[0] or request.get("tool") != tool:
            return False
        used[0] = True
        return True
    confirm.screen = bool(screen)
    return confirm


async def run(row_id: int | None = None, *, ws: Any = None, device: str | None = None, voice: bool = True,
              confirmer: Any = None, dispatch: Callable | None = None) -> dict:
    """Undo journal row ``row_id`` (default: the latest completed one on ``device``). ``voice`` defaults to True: an
    undo whose origin is unknown is treated as voice-low and asks unless it is a notify/desktop action. Never raises;
    returns ``{"ok", "text", "state", "journal_id"}``."""
    try:
        row = journal.get(row_id) if row_id is not None else last_candidate(device)
    except journal.JournalError:
        return _reply(False, "I don't have a record of that.", "missing", row_id)
    if row is None:
        return _reply(False, lines.pick("undo.none"), "none")
    st = status(row)
    if st["state"] != "undoable":
        return _refusal(row, st)
    rid = int(row["id"])
    if rid in _inflight:
        return _reply(False, "I'm already undoing that.", "in_progress", rid)
    _inflight.add(rid)
    try:
        return await _run_inverse(row, ws=ws, device=device, voice=voice, confirmer=confirmer, dispatch=dispatch)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - report, never crash the socket
        log.exception("undo of side effect %s crashed", rid)
        return _reply(False, "I couldn't undo that.", "error", rid)
    finally:
        _inflight.discard(rid)


async def _run_inverse(row: dict, *, ws: Any, device: str | None, voice: bool, confirmer: Any,
                       dispatch: Callable | None) -> dict:
    from hub.agent import risk as risk_gate
    from hub.tools import registry
    rid = int(row["id"])
    resolved = _resolve_inverse(row)
    if resolved is None:
        return _reply(False, f"I don't have what I need to undo {_name(row)}.", "no_inverse", rid)
    tool, args = resolved
    target_device = row.get("device") or device
    if tool == "file_delete" and not _copy_unchanged(row):
        return _reply(False, "I left that copy alone because it has changed since I made it.", "changed", rid)
    call = gate.build_call(tool, args, target_device)
    decision = gate.decide(call, gate.GateContext(attended=True, initiator="user", taint="none"), gate.state_from_settings())
    if decision.verdict is gate.Verdict.DENY:
        return _reply(False, f"I can't undo that right now: {decision.reason}.", "denied", rid)
    ac = gate.is_always_confirm(call)
    must_ask = decision.verdict is gate.Verdict.ASK or ac or (voice and call.domain not in VOICE_FREE_DOMAINS)
    on_screen = False
    if must_ask:
        reason = "undo requested by voice: confirm on screen" if voice and decision.verdict is not gate.Verdict.ASK else decision.reason
        approved, denied = await risk_gate.request_confirmation(
            ws, tool=tool, summary=registry._summarize(tool, args), log_summary=registry._log_summary(tool, args),
            preview=registry._preview(tool, args), risk=call.risk if call.risk != "none" else "destructive",
            reason=reason, target_device=target_device, confirmer=confirmer,
            timeout=registry.CONFIRMATION_TIMEOUT_SECONDS)
        if denied is not None:
            return _reply(False, "Okay, I left it as it is.", "declined", rid)
        _rec = risk_gate.approval_record()
        on_screen = bool(_rec and _rec.get("tool") == tool and _rec.get("screen") is True)
    jctx: dict[str, Any] = {"initiator": "user", "attended": True, "task_id": f"undo:{rid}", "taint": "none"}
    if ac:
        row_ap = approvals.request(mode="live", tool=tool, args=args, device=target_device, risk=call.risk,
                                   summary=registry._summarize(tool, args))
        approvals.decide(row_ap["id"], True, "user")
        approvals.consume(row_ap["id"], tool=tool, args=args, device=target_device, attended=True)
        jctx["approval_id"] = row_ap["id"]
    run_tool = dispatch or registry.async_dispatch

    async def go() -> str:
        raw = await run_tool(tool, args, ws, target_device, confirmer=_once(tool, screen=on_screen))
        res = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(res, dict) or res.get("ok") is False:
            raise _UndoFailed(str((res or {}).get("error") if isinstance(res, dict) else "no result")[:200])
        return "undone"

    call_d = {"tool": tool, "args": args, "device": target_device, "domain": call.domain, "risk": call.risk,
              "always_confirm": call.always_confirm}
    try:
        await journal.dispatch(call_d, jctx, go)
    except _UndoFailed as e:
        _record(rid, False, str(e))
        return _reply(False, "I tried to undo that, but it didn't work.", "undo_failed", rid)
    except journal.JournalError as e:
        log.warning("undo of %s refused by the journal: %s", rid, e)
        return _reply(False, "I couldn't undo that safely.", "refused", rid)
    if not _record(rid, True, "undone"):
        return _reply(False, "I undid it, but couldn't record that.", "unrecorded", rid)
    return _reply(True, f"Done. I undid {_what_was(row)}.", "undone", rid)


def _copy_unchanged(row: Mapping) -> bool:
    """L4: undoing a file_copy deletes the copy; never when it was edited since (size differs from what was copied, or
    its mtime is later than the moment the copy finished). Anything we cannot verify counts as changed."""
    pre = row.get("pre_state")
    if not isinstance(pre, Mapping) or "copy" not in pre:
        return True                                     # not a copy undo (a plain inverse delete): nothing to compare
    try:
        st = os.stat(str(pre["copy"]))
        if pre.get("size") is None or st.st_size != int(pre["size"]):
            return False
        ended = datetime.fromisoformat(str(row.get("ended_at")).replace("Z", "+00:00"))
        if ended.tzinfo is None:
            ended = ended.replace(tzinfo=timezone.utc)
        return st.st_mtime <= ended.timestamp() + 2.0
    except (OSError, ValueError, TypeError):
        return False


def _record(rid: int, ok: bool, detail: str) -> bool:
    try:
        journal.record_undo(rid, ok, detail)
        return True
    except journal.JournalError:
        log.warning("could not record undo of %s", rid, exc_info=True)
        return False


def _what_was(row: Mapping) -> str:
    return _name(row).replace("the ", "", 1) if _name(row).startswith("the ") else _name(row)

# ------------------------------------------------------------------------------------------------- whole task (P05a)

MAX_TASK_ROWS = 200
_task_inflight: set[str] = set()
_SETTLED = ("done", "undo_failed", "undone", "unknown", "intent")


def _task_rows(task_id: str) -> list[dict]:
    """Journal rows for one task, newest first. ``undo:*`` tasks (an undo's own rows) are never listed."""
    if not isinstance(task_id, str) or not task_id or task_id.startswith("undo:"):
        return []
    conn = journal._conn()
    try:
        rows = conn.execute("SELECT * FROM side_effects WHERE task_id=? AND status IN (%s) ORDER BY id DESC LIMIT ?"
                            % ",".join("?" * len(_SETTLED)), (task_id, *_SETTLED, MAX_TASK_ROWS)).fetchall()
        return [journal._row(r) for r in rows]  # type: ignore[misc]
    finally:
        conn.close()


def _task_state(row: Mapping) -> str:
    """undoable | irreversible | too_late | undone | failed | unknown (an unresolved row stops a task undo, I12)."""
    st = row.get("status")
    if st in ("intent", "unknown"):
        return "unknown"
    if st == "undo_failed":
        return "failed"
    s = status(row)["state"]
    return "irreversible" if s == "no_inverse" else s


def preflight_task(task_id: str) -> dict:
    """What a whole-task undo would do, newest first, without doing it. Fixed-template labels only: tool arguments and
    results are never echoed. ``{"task_id", "items": [{journal_id, tool, label, state}], "undoable", "total"}``."""
    items = [{"journal_id": r["id"], "tool": r.get("tool"), "label": _name(r), "state": _task_state(r)}
             for r in _task_rows(task_id)]
    return {"task_id": task_id, "items": items, "undoable": sum(1 for i in items if i["state"] == "undoable"),
            "total": sum(1 for i in items if i["state"] != "undone")}


def _cannot(item: Mapping) -> str:
    label, state = item["label"], item["state"]
    if state == "irreversible":
        if item.get("tool") == "file_delete":
            return f"{label} can't be undone by me (it is in the Recycle Bin: restore it from there)"
        return f"{label} can't be undone"
    if state == "too_late":
        return f"it is too late to undo {label}"
    if state == "failed":
        return f"the earlier undo of {label} failed"
    return label


async def run_task(task_id: str, *, ws: Any = None, device: str | None = None, voice: bool = True,
                   confirmer: Any = None, dispatch: Callable | None = None) -> dict:
    """Undo every undoable row of ``task_id``, newest first, each through :func:`run` (same gate, approval and
    voice-low-taint rule; idempotent). Irreversible and too-late rows are reported and skipped; the first failed,
    declined or unresolved (``unknown``) row stops the run. Never raises."""
    pre = preflight_task(task_id)
    if not pre["items"]:
        return {"ok": False, "text": "There is nothing to undo for that task.", "state": "none", "task_id": task_id,
                "undone": 0, "total": 0, "results": []}
    if task_id in _task_inflight:
        return {"ok": False, "text": "I'm already undoing that task.", "state": "in_progress", "task_id": task_id,
                "undone": 0, "total": pre["total"], "results": []}
    _task_inflight.add(task_id)
    done, notes, results, stopped = 0, [], [], None
    try:
        for item in pre["items"]:
            state = item["state"]
            if state == "undone":
                continue
            if state == "unknown":
                stopped = f"I can't tell whether {item['label']} finished, so I stopped there"
                results.append({"journal_id": item["journal_id"], "state": "unknown"})
                break
            if state != "undoable":
                notes.append(_cannot(item))
                results.append({"journal_id": item["journal_id"], "state": state})
                continue
            out = await run(item["journal_id"], ws=ws, device=device, voice=voice, confirmer=confirmer, dispatch=dispatch)
            results.append({"journal_id": item["journal_id"], "state": out["state"]})
            if out["ok"]:
                done += 1
                continue
            reason = {"declined": "you declined", "undo_failed": "it didn't work", "denied": "it isn't allowed right now"
                      }.get(out["state"], "it could not be done safely")
            stopped = f"the undo of {item['label']} stopped: {reason}"
            break
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - report, never crash the socket
        log.exception("task undo of %s crashed", task_id)
        stopped = "something went wrong, so I stopped"
    finally:
        _task_inflight.discard(task_id)
    total = pre["total"]
    parts = [f"Undid {done} of {total}"] + notes + ([stopped] if stopped else [])
    text = "; ".join(parts) + "."
    return {"ok": stopped is None and done > 0, "text": text, "state": "stopped" if stopped else ("undone" if done else "none"),
            "task_id": task_id, "undone": done, "total": total, "results": results}


# Registered in runtime.COMPONENTS so /api/autonomy/status lists it; reached via hub.agent.repair (typed phrases).
COMPONENT = {"name": "undo"}
