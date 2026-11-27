r"""Second redaction pass for the diagnostics file (SP-05): everything that identifies the owner or the machine.

``hub.logs.redact`` masks credentials. A bug report also must not carry who the owner is or what they said, so this
module additionally masks: e-mail addresses, IPv4/IPv6/MAC addresses (loopback and the unspecified address stay: they
identify nothing), host names (this machine's own names learned at run time, plus ``*.ts.net``/``.local``/``.lan`` style
names and the host part of every URL), user names inside file paths (``C:\Users\<name>``, ``/home/<name>``, also the
JSON-escaped and forward-slash spellings), the machine's own user name wherever it appears, and the VALUE of any
``key=value`` / ``"key": "value"`` pair whose key names conversation or memory content (prompt, message, fact, ...).

Public entry points: ``scrub(text)`` (full pass incl. ``logs.redact``) and ``scrub_obj(obj)``.
Everything is linear-time regexes plus literal replacement; it never raises.
"""
from __future__ import annotations

import getpass
import ipaddress
import os
import re
import socket
from typing import Any

from hub import logs

# ---- identifiers ------------------------------------------------------------------------------------------------
_EMAIL = re.compile(r"[\w.%+\-]{1,64}@\w(?:[\w\-]{0,61}\w)?(?:\.[\w\-]{1,63}){1,8}")
_IPV4 = re.compile(r"(?<![\d.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![\d.]*\d)")
_IPV6 = re.compile(r"(?<![0-9A-Fa-f:.])[0-9A-Fa-f:]{2,45}(?![0-9A-Fa-f:])")
_MAC = re.compile(r"(?<![0-9A-Fa-f:\-])(?:[0-9A-Fa-f]{2}[:\-]){5}[0-9A-Fa-f]{2}(?![0-9A-Fa-f:\-])")
_PRIVATE_NAME = re.compile(r"(?i)\b[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9\-]{1,63})*\.(?:ts\.net|local|lan|home|internal|corp|localdomain|home\.arpa)\b")
_URL_HOST = re.compile(r"(?i)\b([a-z][a-z0-9+.\-]{0,15}://)(?:[^\s/@:\"']{0,80}(?::[^\s/@\"']{0,80})?@)?(\[[0-9A-Fa-f:]+\]|[\w.\-]+)")
_KEEP_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1", "[::1]", "example.com", "example.org", "example.net"}
_KEEP_USERS = {"[user]", "public", "default", "all users", "shared"}
# keys that carry what the owner said, what IRIS said, or what it remembers
_CONTENT_KEYS = ("prompt", "system_prompt", "messages", "message", "content", "text", "utterance", "transcript",
                 "reply", "answer", "response", "fact", "facts", "memory", "memories", "query", "goal",
                 "subject", "snippet", "body", "user_text", "summary", "note", "notes", "preview", "caption")
_KEY_ALT = "|".join(sorted((re.escape(k) for k in _CONTENT_KEYS), key=len, reverse=True))
# \x5c is a literal backslash. C:\Users\name, C:/Users/name, JSON-escaped double backslashes, /home/name, /Users/name
_PATH_USER = re.compile(r"(?i)((?:[A-Za-z]:)?(?:\x5c{1,2}|/)(?:Users|home)(?:\x5c{1,2}|/))([^\x5c/\s\"'<>|:*?]{1,64})")
_KV_QUOTED = re.compile(r"(?i)((?:\b|[\"'])(?:" + _KEY_ALT + r")[\"']?\s{0,3}[:=]\s{0,3})"
                        r"(\"(?:[^\"\x5c\r\n]|\x5c.){0,4000}\"|'(?:[^'\x5c\r\n]|\x5c.){0,4000}')")
# the same pair after JSON escaping:  key=\"value\"
_KV_ESCQ = re.compile(r"(?i)(\b(?:" + _KEY_ALT + r")[\"']?\s{0,3}[:=]\s{0,3})\x5c\"(?:[^\x5c]|\x5c(?!\"))*?\x5c\"")
# an unquoted value runs to the end of the line (free text): fail closed
_KV_BARE = re.compile(r"(?i)(\b(?:" + _KEY_ALT + r")=)(?![\"'\x5c])[^\r\n]{1,2000}")
OMITTED = "[omitted]"


def _own_names() -> list[str]:
    """This machine's identifying names, learned at run time (never stored): host names and the OS user."""
    vals: set[str] = set()
    for fn in (socket.gethostname, socket.getfqdn, getpass.getuser):
        try:
            vals.add(fn())
        except Exception:  # noqa: BLE001 - a missing name just means one fewer literal
            pass
    for name in ("COMPUTERNAME", "HOSTNAME", "USERNAME", "USER", "LOGNAME", "USERDOMAIN"):
        v = os.environ.get(name, "")
        if v:
            vals.add(v)
    out = []
    for v in vals:
        v = v.strip()
        if len(v) >= 3 and v.lower() not in {"root", "user", "admin", "localhost", "system", "default"}:
            out.append(v)
            if "." in v:
                out.append(v.split(".")[0]) if len(v.split(".")[0]) >= 3 else None
    return sorted({o for o in out if o}, key=len, reverse=True)


def _ip_sub(m: "re.Match[str]") -> str:
    s = m.group(0)
    if s.startswith("127.") or s == "0.0.0.0":
        return s
    return "[ip]"


def _ipv6_sub(m: "re.Match[str]") -> str:
    s = m.group(0)
    if s.count(":") < 2 or s in ("::1", "::"):
        return s
    try:
        ipaddress.IPv6Address(s)
    except ValueError:
        return s
    return "[ip]"


def _url_sub(m: "re.Match[str]") -> str:
    host = m.group(2)
    if host.lower() in _KEEP_HOSTS or host.startswith("127."):
        return m.group(0)
    if _IPV4.fullmatch(host):          # raw IPs are masked by the ip pass; keep the scheme intact for it
        return m.group(1) + host
    return m.group(1) + "[host]"


def _path_sub(m: "re.Match[str]") -> str:
    return m.group(0) if m.group(2).lower() in _KEEP_USERS else m.group(1) + "[user]"


def _quoted_sub(m: "re.Match[str]") -> str:
    q = m.group(2)[0]
    return f"{m.group(1)}{q}{OMITTED}{q}"


def scrub(text: Any, extra: list[str] | None = None) -> Any:
    """Full diagnostics pass: credential redaction, then identity and content masking."""
    if not isinstance(text, str) or not text:
        return text
    try:
        text = logs.redact(text)
        text = _EMAIL.sub("[email]", text)
        text = _KV_QUOTED.sub(_quoted_sub, text)
        text = _KV_ESCQ.sub(lambda m: m.group(1) + OMITTED, text)
        text = _KV_BARE.sub(lambda m: m.group(1) + OMITTED, text)
        text = _PATH_USER.sub(_path_sub, text)
        text = _URL_HOST.sub(_url_sub, text)
        text = _PRIVATE_NAME.sub("[host]", text)
        text = _MAC.sub("[mac]", text)
        text = _IPV4.sub(_ip_sub, text)
        text = _IPV6.sub(_ipv6_sub, text)
        for lit in (extra or []) + _own_names():
            if lit and len(lit) >= 3:
                text = re.sub(re.escape(lit), "[redacted]", text, flags=re.IGNORECASE)
    except Exception:  # noqa: BLE001 - fail closed: a pass that crashes must not let the raw text through
        return "[redacted: could not be scrubbed]"
    return text


def scrub_obj(obj: Any, extra: list[str] | None = None) -> Any:
    if isinstance(obj, str):
        return scrub(obj, extra)
    if isinstance(obj, dict):
        return {k: scrub_obj(v, extra) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [scrub_obj(v, extra) for v in obj]
    return obj
