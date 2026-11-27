"""Redaction of Google credential shapes for logs and error messages."""
from __future__ import annotations

import re

_ACCESS = re.compile(r"ya29\.[A-Za-z0-9_\-\.]{10,}")
_REFRESH = re.compile(r"1//[0-9A-Za-z_\-]{20,}")
_CLIENT_SECRET = re.compile(r"GOCSPX-[A-Za-z0-9_\-]{8,}")
_PAIR = re.compile(r"(?i)\b(access_token|refresh_token|client_secret|code_verifier|id_token)"
                   r"(\"?\s*[:=]\s*\"?)([^\s\"&,}]+)")
_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9_\-\.~+/]{10,}=*")
_QUERY = re.compile(r"(?i)([?&](?:code|access_token|refresh_token)=)[^&\s]+")


def redact(text: object) -> str:
    s = str(text)
    s = _ACCESS.sub("[redacted-token]", s)
    s = _REFRESH.sub("[redacted-token]", s)
    s = _CLIENT_SECRET.sub("[redacted-secret]", s)
    s = _PAIR.sub(lambda m: f"{m.group(1)}{m.group(2)}[redacted]", s)
    s = _BEARER.sub("Bearer [redacted]", s)
    s = _QUERY.sub(lambda m: m.group(1) + "[redacted]", s)
    return s
