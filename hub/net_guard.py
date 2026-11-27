"""Is a host (or any text that names one) IRIS's OWN hub on loopback?

Tool calls (shell commands, run_python code, http_request, web_fetch) must never reach the hub's own API: it holds the
local-owner endpoints and every admin route. A literal ``127.0.0.1:7865`` is the easy case; the guard also normalises
every way a loopback address is spelled: 127.0.0.0/8, 0.0.0.0 and ``::``, ``::1``, ``::ffff:127.x``, decimal / hex / octal
and short forms (``2130706433``, ``0x7f000001``, ``0177.0.0.1``, ``127.1``), ``localhost``, ``localhost.localdomain``,
``*.localhost``, and any hostname that RESOLVES to loopback.

Standard library only; no module-level side effects.
"""
from __future__ import annotations

import ipaddress
import os
import re
import socket
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout

_NAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"})
_RESOLVE_TIMEOUT = 1.5


def hub_ports() -> set[int]:
    """7865 (prod/dev), 7866 (staging) and HUB_PORT."""
    ports = {7865, 7866}
    try:
        ports.add(int(os.environ.get("HUB_PORT", "") or 0))
    except ValueError:
        pass
    return ports - {0}


def _ip_is_loopbackish(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_unspecified


def host_is_loopbackish(host: str) -> bool:
    """Spelling-level check (no DNS): is ``host`` some form of 127.0.0.0/8, 0.0.0.0, ::, ::1 or localhost?"""
    h = (host or "").strip().strip("[]").split("%")[0].lower().rstrip(".")
    if not h:
        return False
    if h in _NAMES or h.endswith(".localhost"):
        return True
    try:
        return _ip_is_loopbackish(ipaddress.ip_address(h))
    except ValueError:
        pass
    try:  # inet_aton accepts what curl and sockets accept: 127.1, 2130706433, 0x7f000001, 0177.0.0.1, 0x7f.1
        packed = socket.inet_aton(h)
        return _ip_is_loopbackish(ipaddress.IPv4Address(packed))
    except (OSError, ValueError):
        return False


def resolves_to_loopback(host: str) -> bool:
    """True if ``host`` resolves (now) to a loopback / unspecified address. A slow or failing lookup is treated as
    "cannot rule it out" only by callers that choose to (this returns False on failure)."""
    def look() -> bool:
        infos = socket.getaddrinfo(host, None)
        for info in infos:
            try:
                if _ip_is_loopbackish(ipaddress.ip_address(info[4][0].split("%")[0])):
                    return True
            except ValueError:
                continue
        return False
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        return pool.submit(look).result(timeout=_RESOLVE_TIMEOUT)
    except (FutureTimeout, OSError):
        return False
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def is_hub_loopback(host: str, port: int, *, resolve: bool = False) -> bool:
    """``host:port`` is the hub's own loopback listener (``resolve`` adds the DNS check for hostnames)."""
    if port not in hub_ports():
        return False
    if host_is_loopbackish(host):
        return True
    h = (host or "").strip().strip("[]")
    return bool(resolve and h and resolves_to_loopback(h))


_HOSTPORT = re.compile(r"(?P<host>\[[0-9a-fA-F:.%]+\]|[A-Za-z0-9_.\-]+):(?P<port>\d{2,5})(?![\d])")
_PYPAIR = re.compile(r"""['"](?P<host>[^'"\s]{1,255})['"]\s*,\s*(?P<port>\d{2,5})(?![\d])""")
_URLISH = re.compile(r"(?:[a-z][a-z0-9+.-]*://)?(?:[^/\s@'\"]*@)?(?P<host>\[[0-9a-fA-F:.%]+\]|[A-Za-z0-9_.\-]+)(?::(?P<port>\d{2,5}))?", re.I)


def text_targets_hub(text: str, *, resolve: bool = True) -> bool:
    """Does free text (a shell command, Python source, a URL) point at the hub's own loopback port?

    Finds ``host:port`` and ``("host", port)`` pairs, normalises each host (all the loopback spellings above, plus
    hostnames that resolve to loopback when ``resolve``), and flags a match on one of the hub's ports. Also flags a
    bare loopback spelling next to a standalone hub port number. Deliberately over-inclusive: a hit asks the user."""
    if not isinstance(text, str) or not text:
        return False
    ports = hub_ports()
    if not any(re.search(rf"(?<!\d){p}(?!\d)", text) for p in ports):
        return False
    pairs: list[tuple[str, int]] = []
    for rx in (_HOSTPORT, _PYPAIR):
        for m in rx.finditer(text):
            try:
                pairs.append((m.group("host"), int(m.group("port"))))
            except ValueError:
                continue
    tried = 0
    for host, port in pairs:
        if port not in ports:
            continue
        if host_is_loopbackish(host):
            return True
        if resolve and tried < 4 and not host.replace(".", "").isdigit():
            tried += 1
            if resolves_to_loopback(host.strip("[]")):
                return True
    # a loopback spelling anywhere + the hub port as its own token (`socket.connect((h, PORT))`, `-p 7865 localhost`)
    for tok in re.split(r"[\s'\"(),;=]+", text):
        if tok and "/" not in tok and ":" not in tok.replace("::", "") and host_is_loopbackish(tok) and tok not in ("0", "."):
            return True
    return False
