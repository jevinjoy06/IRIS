"""Event sources (autonomy v2 R12): normalise raw events onto the ``signals`` bus topic with a taint label.

Everything here is *names only*. File paths, window titles, sender names and subjects are third-party text:
they are sanitised (``hub.mcp.sanitize.clean_text``), capped and never carry file contents. Taint labels follow
the design table (§5.7):

    mail, calendar            strict   (remote authors)
    file (names)              low
    process (names), device   none for ids/connect/disconnect, low for window titles / process names
    threshold                 none     (numeric metric from a whitelist)

Because a paired device agent can lie (threat A4), device-reported events are re-sanitised, re-limited and
protected paths are dropped again here; the client-side filters are a courtesy, not the control.

The hub never trusts a ``taint`` field inside the raw event: the label is decided by the source kind only.
"""
from __future__ import annotations

import hashlib
import logging
import re
from collections import deque
from typing import Any, Callable

from hub import clock, events
from hub.mcp import sanitize

log = logging.getLogger("iris.autonomy.sources")

TEXT_CAP = 160
NAME_CAP = 120
MAX_PER_MIN_PER_SOURCE = 30
MAX_SEEN = 500
DEDUPE_S = 60.0

TAINT = {"mail": "strict", "calendar": "strict", "file": "low", "process": "low",
         "device": "none", "device_context": "low", "threshold": "none"}

FILE_OPS = ("created", "modified", "deleted")
PROCESS_OPS = ("start", "exit")
CALENDAR_OPS = ("start", "end", "created", "changed")
METRICS = ("battery", "disk_free", "cpu", "temp", "home_sensor")
_DEVICE_FIELDS = ("window", "process")

_PROTECTED_NAMES = {"iris.db", ".env", "config.json", "mcp.json", "runtime", "audit.db", "forge.db", "forge_trusted_hubs.json", "embed_model.pins"}
_PROTECTED_SUBSTR = ("secret", "credential", "iris.db", ".env", "audit", "known_hosts", ".npmrc", ".netrc", ".pgpass", "wallet.dat", "login data", "~1", "id_rsa", "password", "bge-small")
_PROTECTED_SUFFIX = (".pem", ".key", ".pfx", ".kdbx", ".db-wal", ".db-shm", ".ovpn", ".p12", ".jks")
_DOMAIN = re.compile(r"[^a-z0-9.\-]")


def clean(text: Any, cap: int = TEXT_CAP) -> str:
    return sanitize.clean_text(text, cap)


def is_protected_name(name: Any) -> bool:
    parts = [p.lower() for p in re.split(r"[\\/]+", str(name or "")) if p]
    return any(p in _PROTECTED_NAMES or p.endswith(_PROTECTED_SUFFIX) or any(s in p for s in _PROTECTED_SUBSTR)
               for p in parts)


def _base_name(raw: Any) -> str:
    """Last path component only, sanitised: a full path never leaves this function."""
    parts = [p for p in re.split(r"[\\/]+", str(raw or "")) if p]
    return clean(parts[-1] if parts else "", NAME_CAP)


def _sig(kind: str, key: str, taint: str, title: str, detail: str, data: dict, severity: str = "info") -> dict:
    sig = {"kind": kind, "source": kind.split(".")[0], "severity": severity, "key": key[:120], "title": title,
           "detail": detail, "data": data, "taint": taint, "origin": "event_source"}
    if taint != "none":
        sig["data"] = {**data, "untrusted": True}  # same convention as connectors_signals: never auto-act
    return sig


def _get(ev: Any, key: str, default: Any = None) -> Any:
    return ev.get(key, default) if isinstance(ev, dict) else getattr(ev, key, default)


# ------------------------------------------------------------------ normalisers (pure; return a signal or None)

def normalise_mail(ev: Any) -> dict | None:
    """``mail.*`` connector event -> strict-taint signal. Match fields: from, from_domain, label, subject."""
    if not str(_get(ev, "type", "")).startswith("mail."):
        return None
    sender = clean(_get(ev, "from") or _get(ev, "sender"), 120)
    addr = sender.rsplit("@", 1)
    domain = _DOMAIN.sub("", addr[1].lower())[:80] if len(addr) == 2 else ""
    subject = clean(_get(ev, "title") or _get(ev, "subject"), TEXT_CAP)
    ident = str(_get(ev, "id") or hashlib.sha1(f"{sender}{subject}".encode()).hexdigest()[:12])
    data = {"from": sender, "from_domain": domain, "label": clean(_get(ev, "label"), 40), "subject": subject,
            "connector": clean(_get(ev, "connector"), 40)}
    return _sig("mail.new", f"mail:{clean(ident, 60)}", TAINT["mail"], "New mail", subject, data,
                "low" if _get(ev, "urgent") else "info")


def normalise_calendar(ev: Any) -> dict | None:
    t = str(_get(ev, "type", ""))
    if not t.startswith("calendar."):
        return None
    op = {"calendar.upcoming": "start", "calendar.changed": "changed"}.get(t)
    explicit = str(_get(ev, "op") or "")
    op = explicit if explicit in CALENDAR_OPS else op
    if op is None:
        return None
    title = clean(_get(ev, "title"), TEXT_CAP)
    offset = _get(ev, "offset_min")
    data = {"calendar": clean(_get(ev, "calendar") or _get(ev, "account"), 60), "title": title, "op": op,
            "offset_min": offset if isinstance(offset, int) and not isinstance(offset, bool) else None,
            "when": clean(_get(ev, "when"), 40)}
    return _sig(f"calendar.{op}", f"calendar:{clean(_get(ev, 'id') or title, 60)}:{op}", TAINT["calendar"],
                "Calendar " + op, title, data)


def normalise_file(raw: dict) -> dict | None:
    """Device ``file_event`` -> low-taint signal. Names only; protected names dropped."""
    if not isinstance(raw, dict) or raw.get("op") not in FILE_OPS:
        return None
    name = _base_name(raw.get("name"))
    label = _base_name(raw.get("dir"))
    if not name or not label or is_protected_name(name) or is_protected_name(label):
        return None
    data = {"dir": label, "name": name, "op": raw["op"]}
    return _sig(f"file.{raw['op']}", f"file:{label}/{name}", TAINT["file"], f"File {raw['op']}", f"{label}/{name}", data)


def normalise_process(device: str, raw: dict) -> dict | None:
    if not isinstance(raw, dict) or raw.get("op") not in PROCESS_OPS:
        return None
    proc = clean(raw.get("process"), 80).lower()
    if not proc or "/" in proc or "\\" in proc:
        return None
    dev = clean(device, 64)
    data = {"device": dev, "process": proc, "op": raw["op"]}
    return _sig(f"process.{raw['op']}", f"process:{dev}:{proc}:{raw['op']}", TAINT["process"],
                f"{proc} {raw['op']}", dev, data)


def normalise_device_event(device: str, op: str, name: str | None = None) -> dict | None:
    if op not in ("connected", "disconnected"):
        return None
    dev = clean(device, 64)
    # device-supplied free text (``name``) is dropped: it is attacker-controllable and carried no decision value
    data = {"device": dev, "op": op}
    return _sig(f"device.{op}", f"device:{dev}:{op}", TAINT["device"], f"Device {op}", dev, data)


def normalise_device_change(device: str, field: str, old: Any, new: Any) -> dict | None:
    """Context change on a device (foreground window / process). Titles are low taint."""
    if field not in _DEVICE_FIELDS:
        return None
    dev = clean(device, 64)
    data = {"device": dev, "field": field, "from": clean(old, 80), "to": clean(new, 80)}
    return _sig("device.context", f"device:{dev}:{field}", TAINT["device_context"], f"{dev} {field} changed",
                data["to"], data)


def normalise_threshold(metric: str, value: Any, device: str | None = None) -> dict | None:
    if metric not in METRICS or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    dev = clean(device, 64) if device else ""
    data = {"metric": metric, "value": float(value), "device": dev}
    return _sig("threshold.sample", f"threshold:{dev}:{metric}", TAINT["threshold"], metric, f"{value:g}", data)


# ------------------------------------------------------------------ the hub: dedupe, rate limit, publish

class SourceHub:
    """Rate-limits and dedupes normalised events, then publishes them on the ``signals`` topic."""

    def __init__(self, publish: Callable[[dict], Any] | None = None, *, now: Callable[[], float] | None = None,
                 max_per_min: int = MAX_PER_MIN_PER_SOURCE) -> None:
        self._publish = publish or (lambda sig: events.publish("signals", sig))
        self._now = now or (lambda: clock.get().time())
        self.max_per_min = max_per_min
        self._win: dict[str, deque[float]] = {}
        self._seen: dict[str, float] = {}
        self._ctx: dict[str, dict] = {}
        self._online: set[str] = set()
        self._metric_last: dict[str, tuple[float, float]] = {}
        self.dropped = 0

    def emit(self, sig: dict | None) -> bool:
        if sig is None:
            return False
        now = self._now()
        if sig["key"] in self._seen and now - self._seen[sig["key"]] < DEDUPE_S:
            return False
        win = self._win.setdefault(sig["source"], deque())
        while win and now - win[0] >= 60.0:
            win.popleft()
        if len(win) >= self.max_per_min:
            self.dropped += 1
            return False
        win.append(now)
        self._seen[sig["key"]] = now
        if len(self._seen) > MAX_SEEN:
            for k in sorted(self._seen, key=self._seen.get)[: MAX_SEEN // 4]:
                del self._seen[k]
        try:
            self._publish(sig)
        except Exception:  # noqa: BLE001 - a bad subscriber must not break the source
            log.exception("signal publish failed")
            return False
        return True

    # connectors / poller
    def ingest_connector_event(self, ev: Any) -> bool:
        return self.emit(normalise_mail(ev) or normalise_calendar(ev))

    # device agent frames (type file_event / process_event); returns True if a signal was published
    def handle_device_message(self, device: str, data: Any) -> bool:
        if not isinstance(data, dict):
            return False
        t = data.get("type")
        if t == "file_event":
            return self.emit(normalise_file(data))
        if t == "process_event":
            return self.emit(normalise_process(device, data))
        return False

    # registry snapshot as published by events.publish_devices
    def observe_devices(self, snapshot: list[dict]) -> int:
        n = 0
        seen: set[str] = set()
        for d in snapshot if isinstance(snapshot, list) else []:
            if not isinstance(d, dict) or not isinstance(d.get("device_id"), str):
                continue
            dev = d["device_id"]
            seen.add(dev)
            if dev not in self._online:
                n += self.emit(normalise_device_event(dev, "connected", d.get("device_name")))
            ctx = d.get("context") if isinstance(d.get("context"), dict) else {}
            old = self._ctx.get(dev, {})
            if dev in self._online:
                for f in _DEVICE_FIELDS:
                    if ctx.get(f) != old.get(f) and f in ctx:
                        n += self.emit(normalise_device_change(dev, f, old.get(f), ctx.get(f)))
            self._ctx[dev] = ctx
        for dev in self._online - seen:
            n += self.emit(normalise_device_event(dev, "disconnected"))
            self._ctx.pop(dev, None)
        self._online = seen
        return n

    def observe_metric(self, metric: str, value: Any, device: str | None = None, *,
                       min_delta: float = 1.0, min_interval_s: float = 60.0) -> bool:
        """Emit a sample only when it moved by ``min_delta`` or ``min_interval_s`` elapsed (threshold rules
        apply their own hysteresis downstream)."""
        sig = normalise_threshold(metric, value, device)
        if sig is None:
            return False
        now, k = self._now(), sig["key"]
        last = self._metric_last.get(k)
        if last and abs(last[1] - sig["data"]["value"]) < min_delta and now - last[0] < min_interval_s:
            return False
        self._metric_last[k] = (now, sig["data"]["value"])
        self._seen.pop(k, None)  # metric samples are deduped by the delta rule, not the key TTL
        return self.emit(sig)
