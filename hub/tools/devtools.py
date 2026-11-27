"""Media and system control tools: media keys, volume, open a URL, window actions, lock.

The work is done by the FIXED helper ``clients/laptop/devtools_helper.py`` invoked
with a validated argv (never a shell string built from model text). On the hub's
own machine it runs as a subprocess; on another device the hub sends a ``devtool``
message and that device's agent runs its own copy of the helper (which validates
the argv again). A device whose agent predates this message just times out, with
a clear error.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import sys
import uuid
from pathlib import Path

from hub import devices
from hub.tools import remote_exec
from hub.tools.safe_env import build_minimal_env

log = logging.getLogger("iris.devtools")

HELPER_PATH = Path(__file__).resolve().parent.parent.parent / "clients" / "laptop" / "devtools_helper.py"
HELPER_TIMEOUT_S = 30
REMOTE_BUFFER_S = 10

DEVTOOL_NAMES = ("media_control", "volume", "open_url", "window_action", "lock_screen",
                 "process_list", "process_stop", "network_info", "battery_info", "power_action",
                 "set_setting", "screenshot_save")

_TARGET = {"type": "string", "description": (
    "device_id from the Connected devices list; omit to act on the device this request came from.")}

TOOL_DEFINITIONS = [
    {"type": "function", "function": {
        "name": "media_control",
        "description": "Control media playback on a device: play/pause, next track, previous track, stop. "
                       "Use for 'pause the music', 'skip this song'.",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["play_pause", "next", "previous", "stop"]},
            "target_device": _TARGET}, "required": ["action"]}}},
    {"type": "function", "function": {
        "name": "volume",
        "description": "Change the system volume: up/down by a few steps (each step is about 2%), "
                       "toggle mute, or set an absolute level 0-100.",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["up", "down", "mute", "set"]},
            "level": {"type": "integer", "description": "0-100; only for action='set' (values outside are clamped)"},
            "steps": {"type": "integer", "description": "1-10 key presses for up/down (default 5, about 10%)"},
            "target_device": _TARGET}, "required": ["action"]}}},
    {"type": "function", "function": {
        "name": "open_url",
        "description": "Open an http(s) link in the default web browser on a device ('open github.com in my browser'). "
                       "To READ a page yourself use web_fetch or web_browse instead.",
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string", "description": "http:// or https:// URL (a bare domain gets https://)"},
            "target_device": _TARGET}, "required": ["url"]}}},
    {"type": "function", "function": {
        "name": "window_action",
        "description": "Minimize, maximize, restore or close ONE window whose title contains the given text. "
                       "Closing asks the user first. Fails if several windows match (be more specific).",
        "parameters": {"type": "object", "properties": {
            "title": {"type": "string", "description": "Part of the window title"},
            "action": {"type": "string", "enum": ["close", "minimize", "maximize", "restore"]},
            "target_device": _TARGET}, "required": ["title", "action"]}}},
    {"type": "function", "function": {
        "name": "lock_screen",
        "description": "Lock the device's screen (Windows lock). Always asks the user first.",
        "parameters": {"type": "object", "properties": {"target_device": _TARGET}, "required": []}}},
    {"type": "function", "function": {
        "name": "process_list",
        "description": "Which programs are using the most CPU or memory right now: the tool for 'what's eating my CPU', 'what is "
                       "slowing my PC down', 'what is using all my RAM', 'what's running'. Read-only; processes with the same name are grouped.",
        "parameters": {"type": "object", "properties": {
            "top_by": {"type": "string", "enum": ["cpu", "memory"], "description": "Rank by cpu (default) or memory"},
            "limit": {"type": "integer", "description": "How many to list (default 8, max 25)"},
            "target_device": _TARGET}, "required": []}}},
    {"type": "function", "function": {
        "name": "process_stop",
        "description": "Stop (close) a running program by process name (e.g. 'notepad', 'chrome') or pid. ALWAYS asks the "
                       "user first. Refuses system-critical processes and IRIS itself. Use process_list first to find it.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string", "description": "Process name, with or without .exe"},
            "pid": {"type": "integer", "description": "Process id (instead of name)"},
            "target_device": _TARGET}, "required": []}}},
    {"type": "function", "function": {
        "name": "network_info",
        "description": "Network status: Wi-Fi name and signal, IP addresses, whether the internet is reachable, and "
                       "Tailscale status ('is my wifi connected', 'do I have internet', 'am I on tailscale'). Read-only.",
        "parameters": {"type": "object", "properties": {"target_device": _TARGET}, "required": []}}},
    {"type": "function", "function": {
        "name": "battery_info",
        "description": "Battery percentage, whether it is charging, and time left ('how much battery do I have'). Read-only.",
        "parameters": {"type": "object", "properties": {"target_device": _TARGET}, "required": []}}},
    {"type": "function", "function": {
        "name": "power_action",
        "description": "Put the device to sleep or turn the display off. ALWAYS asks the user first (sleep drops "
                       "the connection to this device).",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["sleep", "display_off"]},
            "target_device": _TARGET}, "required": ["action"]}}},
    {"type": "function", "function": {
        "name": "set_setting",
        "description": "Change a Windows setting: dark_mode (value 'on' = dark theme, 'off' = light) or do_not_disturb "
                       "(value 'on' = mute banner notifications). Both are instantly reversible, so no confirmation is "
                       "needed; the result says how to undo it.",
        "parameters": {"type": "object", "properties": {
            "setting": {"type": "string", "enum": ["dark_mode", "do_not_disturb"]},
            "value": {"type": "string", "enum": ["on", "off"]},
            "target_device": _TARGET}, "required": ["setting", "value"]}}},
    {"type": "function", "function": {
        "name": "screenshot_save",
        "description": "Take a screenshot and save it as a PNG file; returns the file path. Pass that path as image_path to "
                       "`look` to have it described. Optional path (.png in the home or temp folder); never overwrites.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "Optional .png path to save to"},
            "target_device": _TARGET}, "required": []}}},
]


def _helper():
    """The helper module, loaded from its file (clients/ is not a package). It is the
    single source of input validation, shared with the device side."""
    mod = sys.modules.get("iris_devtools_helper")
    if mod is not None:
        return mod
    spec = importlib.util.spec_from_file_location("iris_devtools_helper", HELPER_PATH)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {HELPER_PATH}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["iris_devtools_helper"] = mod
    spec.loader.exec_module(mod)
    return mod


async def _run_local(argv: list[str]) -> dict:
    """Run the helper on this machine, argv only (no shell)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, str(HELPER_PATH), *argv, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env=build_minimal_env())  # QW-01: never the hub's real env/secrets
    except OSError as e:
        return {"ok": False, "error": f"could not start the devtools helper: {e}"}
    try:
        out, err = await asyncio.wait_for(proc.communicate(), HELPER_TIMEOUT_S)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        return {"ok": False, "error": f"devtools helper timed out after {HELPER_TIMEOUT_S}s"}
    text = out.decode("utf-8", "replace").strip()
    try:
        data = json.loads(text.splitlines()[-1])
        if isinstance(data, dict):
            return data
    except (ValueError, IndexError):
        pass
    return {"ok": False, "error": "devtools helper gave no result: " + err.decode("utf-8", "replace").strip()[:300]}


async def _run_remote(device_id: str, argv: list[str]) -> dict:
    agent_ws = devices.get_agent_ws(device_id)
    if agent_ws is None:
        return {"ok": False, "error": f"device '{device_id}' has no active agent connection"}
    request_id = str(uuid.uuid4())
    future = asyncio.get_running_loop().create_future()
    remote_exec._pending_exec[request_id] = (future, agent_ws)
    try:
        await agent_ws.send_json({"type": "devtool", "request_id": request_id, "argv": argv})
        return await asyncio.wait_for(future, timeout=HELPER_TIMEOUT_S + REMOTE_BUFFER_S)
    except asyncio.TimeoutError:
        return {"ok": False, "error": "device did not respond in time (its agent may need updating "
                                      "to support media/system control)"}
    except Exception as e:  # noqa: BLE001 - surface any transport failure as a tool error
        return {"ok": False, "error": f"failed to reach device agent: {e}"}
    finally:
        remote_exec._pending_exec.pop(request_id, None)


async def run(tool: str, args: dict, origin_device_id: str | None = None) -> dict:
    """Validate, pick the target device, run the helper there. Always returns a dict
    with ``ok`` (and a non-empty ``error`` when not ok)."""
    if tool not in DEVTOOL_NAMES:
        return {"ok": False, "error": f"unknown devtools tool '{tool}'"}
    args = args if isinstance(args, dict) else {}
    if tool == "screenshot_save":     # live view: IRIS never captures the screen while a live tile is showing
        from hub import livecams
        refusal = livecams.refusal_if_active()
        if refusal:
            return refusal
    helper = _helper()
    try:
        argv = helper.build_argv(tool, args)
    except helper.HelperError as e:
        return {"ok": False, "error": str(e)}

    target = args.get("target_device") or origin_device_id
    if not target:
        target = devices.get_hub_device_id()
    if not target:
        return {"ok": False, "error": "no target device specified and no origin device known"}
    if not isinstance(target, str):
        return {"ok": False, "error": "target_device must be a device_id string"}
    resolved, err = devices.resolve_device(target)
    if resolved is None:
        return {"ok": False, "error": err or f"device '{target}' is not currently connected"}

    is_local = devices.is_hub_device(resolved) or devices.refers_to_hub(resolved)
    result = await (_run_local(argv) if is_local else _run_remote(resolved, argv))
    if not isinstance(result, dict):
        result = {"ok": False, "error": "device returned an unreadable result"}
    result.pop("type", None)
    result.pop("request_id", None)
    if not result.get("ok") and not result.get("error"):
        result["error"] = f"{tool} failed on {resolved} with no details"
    result.setdefault("device", resolved)
    return result
