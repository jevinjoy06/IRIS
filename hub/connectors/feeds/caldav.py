"""CalDAV, READ ONLY: one ``REPORT calendar-query`` for a time window, through the SSRF-pinned client.

Credentials (HTTP Basic) live in the SecretStore with the subscription, are sent only to the subscription's own
origin over https, and never appear in tool arguments, logs or results. Redirects are not followed for REPORT
(the pinned client refuses them for non-GET methods), so credentials cannot be bounced elsewhere. There is no
PUT/DELETE here: writing to CalDAV is deliberately not built.
"""
from __future__ import annotations

import base64
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

from hub.connectors.feeds import fetch as fetch_mod
from hub.connectors.feeds import ics

MAX_RESPONSES = 500

_BODY = """<?xml version="1.0" encoding="utf-8"?>
<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
  <d:prop><c:calendar-data/></d:prop>
  <c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">
    <c:time-range start="{start}" end="{end}"/>
  </c:comp-filter></c:comp-filter></c:filter>
</c:calendar-query>"""
_FORBIDDEN = re.compile(rb"<!\s*(DOCTYPE|ENTITY)", re.IGNORECASE)


def parse_multistatus(xml_text: str) -> list[str]:
    """The calendar-data payloads of a 207 response. Refuses DOCTYPE/ENTITY (XXE, billion laughs)."""
    raw = xml_text.encode("utf-8", "replace")
    if len(raw) > fetch_mod.MAX_BYTES or _FORBIDDEN.search(raw) or _FORBIDDEN.search(raw.replace(b"\x00", b"")):
        return []
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return []
    out = []
    for el in root.iter():
        if isinstance(el.tag, str) and el.tag.endswith("}calendar-data") and el.text:
            out.append(el.text)
            if len(out) >= MAX_RESPONSES:
                break
    return out


async def fetch_events(url: str, username: str, password: str, start: datetime, end: datetime,
                       tz=None) -> tuple[list[ics.IcsEvent], str | None]:
    """(events, error). The URL must already be normalised (https)."""
    f = "%Y%m%dT%H%M%SZ"
    body = _BODY.format(start=start.astimezone(timezone.utc).strftime(f),
                        end=end.astimezone(timezone.utc).strftime(f)).encode("utf-8")
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    res = await fetch_mod.fetch(url, method="REPORT", body=body, ctype="application/xml; charset=utf-8",
                                headers={"Authorization": "Basic " + token, "Depth": "1"})
    if not res["ok"]:
        return [], res.get("error") or "CalDAV request failed"
    events: list[ics.IcsEvent] = []
    for blob in parse_multistatus(res.get("body", "")):
        events += ics.parse_ics(blob, tz)
        if len(events) >= ics.MAX_EVENTS:
            break
    return events[:ics.MAX_EVENTS], None
