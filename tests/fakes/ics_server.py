"""A fake feed server for tests: httpx.MockTransport routes + fake DNS, injected into the SSRF-pinned client.

Routes are registered per path (``server.route("/cal.ics", body=..., etag=...)``). No sockets are opened. Hosts
resolve through a fake table, so "evil.example" can be pointed at a loopback address to prove the pinned client
refuses it. Includes builders for hostile documents.
"""
from __future__ import annotations

import asyncio
import socket

import httpx

from hub.tools import http_request as hr


class FakeFeedServer:
    def __init__(self) -> None:
        self.routes: dict[str, dict] = {}
        self.requests: list[httpx.Request] = []
        self.dns = {"feeds.example.com": "93.184.216.34", "canvas.school.edu": "151.101.1.1",
                    "evil.example": "127.0.0.1", "meta.example": "169.254.169.254"}

    def route(self, path: str, body: str | bytes = "", *, ctype: str = "text/calendar", etag: str | None = None,
              status: int = 200, location: str | None = None, headers: dict | None = None) -> None:
        self.routes[path] = {"body": body, "ctype": ctype, "etag": etag, "status": status, "location": location,
                             "headers": headers or {}}

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        r = self.routes.get(request.url.path)
        if r is None:
            return httpx.Response(404, text="nope")
        if r["location"]:
            return httpx.Response(302, headers={"location": r["location"]})
        if r["etag"] and request.headers.get("if-none-match") == r["etag"]:
            return httpx.Response(304, headers={"etag": r["etag"]})
        h = {"content-type": r["ctype"], **r["headers"]}
        if r["etag"]:
            h["etag"] = r["etag"]
        body = r["body"]
        return httpx.Response(r["status"], content=body.encode() if isinstance(body, str) else body, headers=h)

    def install(self, monkeypatch) -> "FakeFeedServer":
        dns = self.dns

        async def fake_getaddrinfo(loop_self, host, port, **kw):
            if host not in dns:
                raise socket.gaierror("no such host")
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (dns[host], port))]
        monkeypatch.delenv("IRIS_FETCH_ALLOW_PRIVATE", raising=False)
        monkeypatch.setattr(asyncio.base_events.BaseEventLoop, "getaddrinfo", fake_getaddrinfo)
        monkeypatch.setattr(hr, "_transport", httpx.MockTransport(self._handle))
        return self


def ics(*events: str, extra: str = "") -> str:
    return "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//fake//EN\r\n" + extra + "".join(events) + "END:VCALENDAR\r\n"


def event(uid: str, summary: str, dtstart: str, dtend: str | None = None, *, rrule: str | None = None,
          description: str = "", extra: list[str] | None = None) -> str:
    """dtstart/dtend: complete property lines such as 'DTSTART:20261120T150000Z' or 'DTSTART;VALUE=DATE:20261120'."""
    out = ["BEGIN:VEVENT", f"UID:{uid}", f"SUMMARY:{summary}", dtstart]
    if dtend:
        out.append(dtend)
    if rrule:
        out.append(f"RRULE:{rrule}")
    if description:
        out.append(f"DESCRIPTION:{description}")
    out += extra or []
    out.append("END:VEVENT")
    return "\r\n".join(out) + "\r\n"


def billion_laughs_rss() -> str:
    return ('<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;">'
            '<!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;">]><rss version="2.0"><channel><title>&lol3;</title>'
            '<item><title>&lol3;</title></item></channel></rss>')


def xxe_rss() -> str:
    return ('<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
            '<rss version="2.0"><channel><title>t</title><item><title>&x;</title></item></channel></rss>')


def rss(*items: tuple[str, str], title: str = "News") -> str:
    body = "".join(f"<item><title>{t}</title><description>{d}</description><link>https://n.example/{i}</link></item>"
                   for i, (t, d) in enumerate(items))
    return f'<?xml version="1.0"?><rss version="2.0"><channel><title>{title}</title>{body}</channel></rss>'
