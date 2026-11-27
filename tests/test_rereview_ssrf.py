"""Security re-review 2026-11-19: http_request / web_fetch edge cases (SSRF literal forms, redirects, headers,
approval-card homoglyphs). All network is faked; nothing leaves the process."""
import asyncio
import socket

import httpx
import pytest

from hub.tools import http_request as hr
from hub.tools import web_fetch


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _no_private_override(monkeypatch):
    monkeypatch.delenv("IRIS_FETCH_ALLOW_PRIVATE", raising=False)


@pytest.fixture
def net(monkeypatch):
    """host -> ip DNS; unknown hosts resolve like Windows does for odd IPv4 spellings."""
    dns = {"api.example.com": "93.184.216.34", "other.example.org": "151.101.1.1"}
    seen = []
    handlers = {}

    async def fake_getaddrinfo(self, host, port, **kw):
        h = host.rstrip(".")
        if h == "localhost":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
        if h in ("2130706433", "0x7f000001", "017700000001", "127.1", "0x7f.1", "0177.0.0.1"):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
        if h not in dns:
            raise socket.gaierror("no such host")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (dns[h], port))]
    monkeypatch.setattr(asyncio.base_events.BaseEventLoop, "getaddrinfo", fake_getaddrinfo)

    def handler(request):
        seen.append(request)
        fn = handlers.get("fn")
        return fn(request) if fn else httpx.Response(200, text="ok", headers={"content-type": "text/plain"})
    monkeypatch.setattr(hr, "_transport", httpx.MockTransport(handler))

    class N:
        pass
    n = N()
    n.dns, n.seen, n.handlers = dns, seen, handlers
    return n


@pytest.mark.parametrize("url", [
    "http://2130706433/", "http://0x7f000001/", "http://017700000001/", "http://127.1/", "http://0x7f.1/",
    "http://0177.0.0.1/", "http://localhost./", "http://LOCALHOST/", "http://[::1]/", "http://[::ffff:127.0.0.1]/",
    "http://[::ffff:7f00:1]/", "http://[0:0:0:0:0:ffff:7f00:1]/", "http://[64:ff9b::7f00:1]/",
    "http://[2002:7f00:1::]/", "http://[fec0::1]/", "http://169.254.169.254/latest/meta-data/",
    "http://[fd00:ec2::254]/", "http://100.100.100.200/", "http://0/", "http://0.0.0.0/", "http://[::]/",
    "https://127.0.0.1:8443/", "http://127.0.0.1:7865/api/mcp",
])
def test_literal_and_odd_hosts_blocked_without_a_request(net, url):
    out = hr.run if False else run(hr.request("GET", url))
    assert out["ok"] is False
    assert not net.seen, url


@pytest.mark.parametrize("url", [
    "http://evil.com@127.0.0.1/", "http://127.0.0.1:80@evil.com/", "http://a:b@api.example.com/",
    "http://evil.com\\@127.0.0.1/", "file:///C:/Windows/win.ini", "gopher://127.0.0.1/", "ftp://api.example.com/",
    "http://api.example.com:99999/", "http://api.example.com:-1/", "http://[::1/", "http:///etc/passwd",
])
def test_malformed_or_credentialed_urls_refused(net, url):
    out = run(hr.request("GET", url))
    assert out["ok"] is False and not net.seen


def test_redirect_to_internal_blocked_and_headers_dropped_cross_origin(net):
    def fn(req):
        if req.url.host == "93.184.216.34":
            return httpx.Response(302, headers={"location": "http://127.0.0.1:7865/api/mcp"})
        return httpx.Response(200, text="LEAK")
    net.handlers["fn"] = fn
    out = run(hr.request("GET", "https://api.example.com/", headers={"Authorization": "Bearer SECRETSECRET1"}))
    assert out["ok"] is False and len(net.seen) == 1


def test_redirect_to_other_public_origin_strips_credentials(net):
    def fn(req):
        if req.url.host == "93.184.216.34":
            return httpx.Response(302, headers={"location": "https://other.example.org/x"})
        return httpx.Response(200, text="hi", headers={"content-type": "text/plain"})
    net.handlers["fn"] = fn
    run(hr.request("GET", "https://api.example.com/", headers={"Authorization": "Bearer SECRETSECRET1", "X-Api-Key": "k1k1k1k1"}))
    last = net.seen[-1]
    assert "authorization" not in last.headers and "x-api-key" not in last.headers


@pytest.mark.parametrize("loc", ["file:///C:/Windows/win.ini", "gopher://127.0.0.1/", "//127.0.0.1/", "http://[::1]/",
                                 "javascript:alert(1)", "http://", "https:///x", "ftp://api.example.com/"])
def test_hostile_redirect_locations_never_fetch_internal(net, loc):
    net.handlers["fn"] = lambda req: httpx.Response(302, headers={"location": loc})
    out = run(hr.request("GET", "https://api.example.com/"))
    assert out["ok"] is False
    assert all(r.url.host == "93.184.216.34" for r in net.seen)


def test_non_ascii_header_value_is_a_clean_error_not_a_crash(net):
    out = run(hr.request("GET", "https://api.example.com/", headers={"X-A": "caf\u00e9\u2603"}))
    assert isinstance(out, dict) and out["ok"] is False


def test_response_body_is_capped_while_streaming(net):
    big = b"A" * (hr.MAX_RESPONSE_BYTES * 3)
    net.handlers["fn"] = lambda req: httpx.Response(200, content=big, headers={"content-type": "text/plain"})
    out = run(hr.request("GET", "https://api.example.com/", ))
    assert out["ok"] and len(out["body"]) <= 50_000 and out["truncated"] is True


@pytest.mark.parametrize("ip", ["fec0::1", "fec0:0:0:1::5", "64:ff9b::a00:1", "2002:a00:1::1", "2001:0:4136:e378:8000:63bf:3fff:fdd2"])
def test_transition_and_sitelocal_v6_blocked(ip):
    import ipaddress
    assert web_fetch._is_blocked_ip(ipaddress.ip_address(ip))


def test_card_shows_punycode_for_homoglyph_host():
    s = hr.summarize({"method": "POST", "url": "https://\u0430pi.github.com/repos", "body": "x"})
    assert "xn--" in s, s                       # a Cyrillic 'a' must not look like the real host
    assert "api.github.com" not in s.lower().replace("xn--", "")


def test_card_shows_punycode_for_ace_and_mixed_scripts():
    s = hr.summarize({"method": "GET", "url": "https://p\u0430ypal.com/"})
    assert "xn--" in s


def test_card_never_hides_userinfo_or_port_tricks():
    s = hr.summarize({"method": "POST", "url": "https://api.example.com:443@evil.com/x", "body": "b"})
    assert "evil.com" in s and "api.example.com:443@" in s


# --------------------------------------------------------------------------- web_fetch robustness
@pytest.fixture
def wf(monkeypatch):
    async def ga(self, host, port, **kw):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
    monkeypatch.setattr(asyncio.base_events.BaseEventLoop, "getaddrinfo", ga)
    state = {"fn": lambda r: httpx.Response(200, text="hi", headers={"content-type": "text/plain"})}
    orig = httpx.AsyncClient

    class C(orig):
        def __init__(self, *a, **k):
            k["transport"] = httpx.MockTransport(lambda r: state["fn"](r))
            super().__init__(*a, **k)
    monkeypatch.setattr(httpx, "AsyncClient", C)
    return state


@pytest.mark.parametrize("loc", ["javascript:alert(1)", "https:///x", "file:///C:/x", "http://[::1]/"])
def test_web_fetch_hostile_redirect_never_raises(wf, loc):
    wf["fn"] = lambda r: httpx.Response(302, headers={"location": loc})
    out = run(web_fetch.fetch("https://a.example.com/"))
    assert out["ok"] is False


def test_web_fetch_bogus_charset_never_raises(wf):
    wf["fn"] = lambda r: httpx.Response(200, content=b"hi", headers={"content-type": "text/plain; charset=bogus-xyz"})
    out = run(web_fetch.fetch("https://a.example.com/"))
    assert isinstance(out, dict)
