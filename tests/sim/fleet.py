"""In-process fake devices speaking the ``/ws/agent`` protocol through ``hub.devices``.

``FakeDevice`` is the websocket object the hub sees: ``send_json`` receives ``exec_command`` frames and answers
from a pattern -> result table by resolving the hub's pending exec (exactly what the real ``exec_result`` handler
does). ``drop()`` / ``reconnect()`` model a device going away; a command in flight when it drops fails fast.
"""
from __future__ import annotations

import re
from typing import Any

from hub import devices
from hub.tools import remote_exec

DEFAULT_RESULT = {"ok": True, "stdout": "", "stderr": "", "returncode": 0}


class FakeDevice:
    def __init__(self, device_id: str, *, name: str | None = None, voice: bool = False, hub: bool = False,
                 can_execute: bool = True, exec_table: "list[tuple[str, dict]] | None" = None,
                 store: Any = None) -> None:
        self.device_id = device_id
        self.name = name or device_id
        self.voice = voice
        self.hub = hub
        self.can_execute = can_execute
        self.exec_table: list[tuple[str, dict]] = list(exec_table or [])
        self.store = store                     # the runtime's ContextStore (context frames)
        self.sent: list[dict] = []             # every frame the hub sent this device
        self.commands: list[str] = []          # commands executed here
        self.connected = False
        self.hang_exec = False                 # swallow exec_command (device goes quiet mid-exec)

    # -- the websocket the hub talks to -----------------------------------------------------------------
    async def send_json(self, msg: dict) -> None:
        self.sent.append(msg)
        if msg.get("type") != "exec_command" or self.hang_exec or not self.connected:
            return
        cmd = str(msg.get("command", ""))
        self.commands.append(cmd)
        result = self.result_for(cmd)
        remote_exec.resolve_exec_result(msg["request_id"], self, {**result, "type": "exec_result"})

    def result_for(self, cmd: str) -> dict:
        for pattern, result in self.exec_table:
            if re.search(pattern, cmd):
                return dict(result)
        return dict(DEFAULT_RESULT)

    # -- lifecycle --------------------------------------------------------------------------------------
    def connect(self) -> None:
        if self.hub:
            devices.register_hub_self()
        else:
            devices.register_agent(self.device_id, self.name, self)
            if self.voice:
                devices.register_chat(self.device_id, self.name, self)
        self.connected = True

    reconnect = connect

    def drop(self) -> None:
        """Disconnect: pending commands for this socket fail immediately."""
        if not self.hub:
            devices.unregister_agent(self)
            devices.unregister_chat(self)
        remote_exec.fail_pending_for_ws(self)
        self.connected = False

    # -- context frames (what clients/laptop/context_sensor.py sends) ------------------------------------
    def send_context(self, **fields: Any) -> dict | None:
        frame = {"window": fields.pop("window", ""), "process": fields.pop("process", ""),
                 "idle_s": fields.pop("idle_s", 0), **fields}
        if self.store is None:
            raise RuntimeError("FakeDevice has no context store")
        stored = self.store.update(self.device_id, frame)
        if stored is not None:
            devices.set_context(self.device_id, dict(stored))
        return stored


class FakeFleet:
    def __init__(self, store: Any = None) -> None:
        self.store = store
        self.devices: dict[str, FakeDevice] = {}

    @classmethod
    def from_spec(cls, spec: "list[dict]", store: Any = None) -> "FakeFleet":
        fleet = cls(store)
        for d in spec or []:
            fleet.add(FakeDevice(d["id"], name=d.get("name"), voice=bool(d.get("voice")),
                                 hub=bool(d.get("hub")), can_execute=d.get("can_execute", True),
                                 exec_table=[(p, r) for p, r in (d.get("exec") or {}).items()],
                                 store=store))
        return fleet

    def add(self, dev: FakeDevice) -> FakeDevice:
        dev.store = dev.store or self.store
        self.devices[dev.device_id] = dev
        return dev

    def __getitem__(self, device_id: str) -> FakeDevice:
        return self.devices[device_id]

    def connect_all(self) -> None:
        for d in self.devices.values():
            d.connect()

    def drop_all(self) -> None:
        for d in self.devices.values():
            if d.connected:
                d.drop()
