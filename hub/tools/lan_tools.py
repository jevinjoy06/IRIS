"""LAN tools (W6-08): lan_devices, port_check, wake_on_lan. Hub machine only.

* ``lan_devices``: the ARP table only (``arp -a`` through argv_runner). Nothing is sent; only private unicast IPv4
  neighbours are listed. Read-only.
* ``port_check``: a TCP connect to ONE private-range IPv4 literal (RFC 1918; never loopback, link-local, public, a
  hostname or IPv6, so no DNS and no way to reach the internet) on at most 5 ports, 1.5 s each, 6 calls per minute.
  It is a reachability check on a machine the owner names, not a scanner. Gated (asks every call), egress
  ``network-opens``.
* ``wake_on_lan``: a magic packet (UDP, 102 bytes) ONLY to a device the owner registered in the admin-only
  ``wol_devices`` setting (unicast MAC; broadcast ``255.255.255.255`` or a private IPv4). The model picks a registered
  NAME, never a MAC or an address. 1 packet per device per 10 s, 20 per hour. Gated, egress ``network-opens``.

Network access goes through two seams (``_tcp_connect``, ``_send_udp``) that tests replace; no module-level socket.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket

from hub import clock
from hub.tools import policy_decl
from hub.tools import system_read2 as s2
from hub.tools.system_read import ToolError, _fn, _text

CONNECT_TIMEOUT_S = 1.5
MAX_PORTS = 5
PORT_CALLS_PER_MIN = 6
WOL_MIN_INTERVAL_S = 10.0
WOL_PER_HOUR = 20
WOL_PORT = 9
MAC_RE = re.compile(r"[0-9a-f]{2}(?::[0-9a-f]{2}){5}")
_ARP_LINE = re.compile(r"^\s*(\d{1,3}(?:\.\d{1,3}){3})\s+([0-9a-fA-F]{2}(?:-[0-9a-fA-F]{2}){5})\s+(\w+)\s*$")
_calls: dict[str, list[float]] = {"port": [], "wol_all": []}
_wol_last: dict[str, float] = {}


_RFC1918 = tuple(ipaddress.IPv4Network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def _hub_lan_addrs() -> set[str]:
    """The hub machine's own IPv4 addresses (seam for tests). Nothing is sent."""
    out: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            out.add(info[4][0])
    except OSError:
        pass
    return out


def allowed_lan_nets() -> list[ipaddress.IPv4Network]:
    """The only networks port_check may probe: the /24 of each of the hub's own RFC 1918 addresses plus the /24 of every
    registered wake-on-LAN device's (non-global) broadcast address. The model never widens this (SA-W6-B M5)."""
    nets: list[ipaddress.IPv4Network] = []
    for a in _hub_lan_addrs():
        ip = private_lan_ip(a)
        if ip is not None:
            nets.append(ipaddress.IPv4Network(f"{ip}/24", strict=False))
    for d in load_wol_devices():
        bc = private_lan_ip(d.get("broadcast"))
        if bc is not None:
            nets.append(ipaddress.IPv4Network(f"{bc}/24", strict=False))
    return nets


def port_target_refusal(ip: "ipaddress.IPv4Address") -> str | None:
    """None when ``ip`` may be probed, else why not."""
    if str(ip) in _hub_lan_addrs():
        return "that is the hub machine itself; port_check never probes the hub"
    for n in allowed_lan_nets():
        if ip in n and ip != n.network_address and ip != n.broadcast_address:
            return None
    return ("host is not on the hub's own local network or a network the owner registered for wake-on-LAN "
            "(wol_devices); port_check only checks machines there")


def reset() -> None:
    _calls["port"].clear()
    _calls["wol_all"].clear()
    _wol_last.clear()


def _now() -> float:
    return clock.get().monotonic()


def private_lan_ip(host: object) -> "ipaddress.IPv4Address | None":
    """The address when ``host`` is a plain private unicast IPv4 literal, else None (hostnames are never resolved)."""
    if not isinstance(host, str) or not re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", host.strip()):
        return None
    try:
        ip = ipaddress.IPv4Address(host.strip())
    except ValueError:
        return None
    # explicit RFC 1918 only: ip.is_private also admits documentation / benchmark space (192.0.2/24, 198.51.100/24, 203.0.113/24,
    # 198.18/15 used by VPN "fake IP" setups, 192.0.0/24) which is never a home LAN (SA-W6-B M5)
    if (not any(ip in n for n in _RFC1918) or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified
            or ip.is_reserved or str(ip) == "255.255.255.255"):
        return None
    return ip


async def lan_devices(args: dict) -> dict:
    out, err = await s2.run_allowed("arp", ("-a",))
    if err:
        return s2.fail(err)
    seen, rows = set(), []
    for line in out.splitlines():
        m = _ARP_LINE.match(line)
        if not m:
            continue
        ip = private_lan_ip(m.group(1))
        mac = m.group(2).lower().replace("-", ":")
        if ip is None or mac == "ff:ff:ff:ff:ff:ff" or (str(ip), mac) in seen or int(mac[:2], 16) & 1:
            continue
        seen.add((str(ip), mac))
        rows.append({"ip": str(ip), "mac": mac, "type": _text(m.group(3), 12)})
    rows.sort(key=lambda r: tuple(int(x) for x in r["ip"].split(".")))
    return s2.result({"devices": rows[:256], "total": len(rows),
                      "note": "the ARP table only (machines this PC talked to recently); nothing was scanned"})


async def _tcp_connect(ip: str, port: int, timeout_s: float) -> str:
    """'open' | 'closed' | 'no answer'. The only place a TCP socket is opened."""
    try:
        _r, w = await asyncio.wait_for(asyncio.open_connection(ip, port), timeout_s)
    except asyncio.TimeoutError:
        return "no answer"
    except OSError:
        return "closed"
    w.close()
    try:
        await w.wait_closed()
    except OSError:
        pass
    return "open"


def _ports(args: dict) -> list[int]:
    raw = args.get("ports", args.get("port"))
    if isinstance(raw, (int, float, str)) and not isinstance(raw, bool):
        raw = [raw]
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_PORTS:
        raise ToolError(f"give 1 to {MAX_PORTS} ports")
    out = []
    for p in raw:
        n = s2.to_int(p, 1, 65535)
        if n is None:
            raise ToolError("every port must be an integer from 1 to 65535")
        if n not in out:
            out.append(n)
    return out


def _rate_ok(bucket: list[float], limit: int, window: float) -> bool:
    now = _now()
    bucket[:] = [t for t in bucket if now - t < window]
    if len(bucket) >= limit:
        return False
    bucket.append(now)
    return True


async def port_check(args: dict) -> dict:
    ip = private_lan_ip(args.get("host"))
    if ip is None:
        raise ToolError("host must be a private LAN IPv4 address such as 192.168.1.20 (no names, no public or "
                        "loopback addresses; this tool only checks machines on the local network)")
    why = port_target_refusal(ip)
    if why:
        raise ToolError(why)
    ports = _ports(args)
    if not _rate_ok(_calls["port"], PORT_CALLS_PER_MIN, 60.0):
        return s2.fail("port_check is rate limited (6 calls a minute); try again shortly")
    results = []
    for p in ports:
        results.append({"port": p, "state": await _tcp_connect(str(ip), p, CONNECT_TIMEOUT_S)})
    return s2.result({"host": str(ip), "ports": results})


def load_wol_devices() -> list[dict]:
    """Registered devices, re-validated here (the setting validator is the first line, this is the second)."""
    try:
        from hub import settings
        raw = settings.get("wol_devices")
        data = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:  # noqa: BLE001 - unreadable setting means no device may be woken
        return []
    out = []
    for e in data if isinstance(data, list) else []:
        if not isinstance(e, dict) or not isinstance(e.get("name"), str) or not isinstance(e.get("mac"), str):
            continue
        mac = e["mac"].lower().replace("-", ":")
        bc = e.get("broadcast", "255.255.255.255")
        if not MAC_RE.fullmatch(mac) or int(mac[:2], 16) & 1 or set(mac.replace(":", "")) <= {"0"} \
                or set(mac.replace(":", "")) <= {"f"}:
            continue
        if bc != "255.255.255.255" and private_lan_ip(bc) is None:
            continue
        out.append({"name": e["name"], "mac": mac, "broadcast": bc})
    return out


def magic_packet(mac: str) -> bytes:
    raw = bytes.fromhex(mac.replace(":", ""))
    if len(raw) != 6:
        raise ValueError("bad mac")
    return b"\xff" * 6 + raw * 16


def _send_udp_sync(packet: bytes, addr: str, port: int) -> None:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.settimeout(2.0)
        s.sendto(packet, (addr, port))
    finally:
        s.close()


async def _send_udp(packet: bytes, addr: str, port: int) -> None:
    """The only place a UDP socket is opened."""
    await asyncio.to_thread(_send_udp_sync, packet, addr, port)


async def wake_on_lan(args: dict) -> dict:
    devices = load_wol_devices()
    if not devices:
        return s2.fail("no wake-on-LAN devices are registered. The owner adds them in Settings (wol_devices); "
                       "they cannot be added from chat.")
    name = args.get("name")
    if name in (None, ""):
        if len(devices) != 1:
            raise ToolError("which device? registered: " + ", ".join(d["name"] for d in devices))
        name = devices[0]["name"]
    if not isinstance(name, str) or len(name) > 60:
        raise ToolError("name must be a registered device name")
    dev = next((d for d in devices if d["name"] == name.strip().lower()), None)
    if dev is None:
        raise ToolError("unknown device. registered: " + ", ".join(d["name"] for d in devices))
    now = _now()
    last = _wol_last.get(dev["name"])
    if last is not None and now - last < WOL_MIN_INTERVAL_S:
        return s2.fail("a wake packet was just sent to that device; wait a few seconds")
    if not _rate_ok(_calls["wol_all"], WOL_PER_HOUR, 3600.0):
        return s2.fail("wake-on-LAN is rate limited (20 an hour)")
    _wol_last[dev["name"]] = now                  # recorded BEFORE the await: a concurrent call must see it (SA-W6-B L1)
    try:
        await _send_udp(magic_packet(dev["mac"]), dev["broadcast"], WOL_PORT)
    except (OSError, ValueError) as e:
        _wol_last.pop(dev["name"], None)          # nothing was sent: the device may be retried at once
        return s2.fail(f"could not send the wake packet: {type(e).__name__}")
    return {"ok": True, "device": dev["name"], "sent": True,
            "note": "a wake packet was sent; the machine needs Wake-on-LAN enabled in its BIOS and network adapter, and "
                    "may take up to a minute to start"}


_IMPLS = {"lan_devices": lan_devices, "port_check": port_check, "wake_on_lan": wake_on_lan}

TOOL_DEFINITIONS = [
    _fn("lan_devices", "Devices on the home network that the hub machine has recently talked to (IP and MAC, from the "
        "ARP table). Use for 'what is on my network', 'is my printer online'. Read-only; it does not scan.", {}),
    _fn("port_check", "Check whether TCP ports are open on one machine on the local network, given its private IP "
        "(for example 192.168.1.20). Use for 'is my NAS web page up', 'is SSH open on the Pi'. Local addresses only, "
        "at most 5 ports per call; asks the owner first.",
        {"host": {"type": "string", "description": "private IPv4 address, e.g. 192.168.1.20"},
         "ports": {"type": "array", "items": {"type": "integer"}, "description": "1-5 port numbers"}}, ["host", "ports"]),
    _fn("wake_on_lan", "Wake a registered machine over the network with a Wake-on-LAN packet. Use for 'wake my desktop', "
        "'turn on the gaming PC'. Only devices the owner registered can be woken; asks the owner first.",
        {"name": {"type": "string", "description": "registered device name; optional when only one is registered"}}),
]

LAN_TOOL_NAMES = frozenset(_IMPLS)


async def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    fn = _IMPLS.get(name)
    if fn is None:
        return {"ok": False, "error": f"unknown tool '{name}'"}
    try:
        return await fn(args if isinstance(args, dict) else {})
    except ToolError as e:
        return {"ok": False, "error": str(e)}


dispatch = async_dispatch = run


def _assess_port(args: dict):
    return "outbound", "opens TCP connections to a machine on your local network"


def _assess_wol(args: dict):
    n = args.get("name")
    who = _text(n, 40) if isinstance(n, str) and n else "a registered device"
    return "outbound", f"sends a Wake-on-LAN packet to {who} on your local network"


policy_decl.declare("lan_devices", policy_decl.ToolPolicy(
    policy="read_only", egress="local", domain="observe", runs_on="hub machine (ARP table via arp -a; sends nothing)",
    result_taint="private"))
policy_decl.declare("port_check", policy_decl.ToolPolicy(
    policy="gated", egress="network-opens", domain="exec", runs_on="hub machine (TCP connect to one private LAN address)",
    result_taint="private", static_assess=_assess_port))
policy_decl.declare("wake_on_lan", policy_decl.ToolPolicy(
    policy="gated", egress="network-opens", domain="exec",
    runs_on="hub machine (one UDP magic packet to a device in the admin-only wol_devices setting)",
    static_assess=_assess_wol))
