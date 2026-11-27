"""SSRF hardening of web_browse: the pinning filter proxy every Chromium connection goes through.

A mock resolver/connector stands in for DNS and the network; nothing leaves the machine."""
import asyncio

import pytest
import pytest_asyncio

from hub.tools import browse


class Net:
    """Records resolutions and connection targets; resolver answers come from a script."""
    def __init__(self, answers):
        self.answers = answers      # host -> list of lists (one per resolution) or a single list
        self.resolved: list[str] = []
        self.connected: list[tuple[str, int]] = []
        self.sent = bytearray()

    async def resolve(self, host, port):
        self.resolved.append(host)
        a = self.answers[host]
        if a and isinstance(a[0], list):
            n = self.resolved.count(host) - 1
            return a[min(n, len(a) - 1)]
        return a

    async def connect(self, ip, port):
        self.connected.append((ip, port))
        net = self

        class W:
            def write(self, b): net.sent.extend(b)
            async def drain(self): pass
            def close(self): pass

        class R:
            async def read(self, n):
                return b""
        return R(), W()


@pytest_asyncio.fixture
async def proxy_net(monkeypatch):
    monkeypatch.delenv("IRIS_FETCH_ALLOW_PRIVATE", raising=False)
    holder = {}

    async def make(answers):
        net = Net(answers)
        p = browse._FilterProxy(resolver=net.resolve, connector=net.connect)
        await p.start()
        holder["p"] = p
        return p, net
    yield make
    if "p" in holder:
        await holder["p"].stop()


async def _send(proxy, raw: bytes) -> bytes:
    r, w = await asyncio.open_connection("127.0.0.1", proxy.port)
    w.write(raw)
    await w.drain()
    try:
        return await asyncio.wait_for(r.read(4096), 3)
    finally:
        w.close()


def _connect(host, port=443):
    return f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode()


@pytest.mark.asyncio
async def test_connect_to_public_host_is_pinned_to_the_checked_ip(proxy_net):
    p, net = await proxy_net({"pub.example": ["93.184.216.34"]})
    out = await _send(p, _connect("pub.example"))
    assert out.startswith(b"HTTP/1.1 200")
    assert net.connected == [("93.184.216.34", 443)] and net.resolved == ["pub.example"]


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["127.0.0.1", "169.254.169.254", "10.1.2.3", "192.168.0.9", "[::1]",
                                  "[::ffff:127.0.0.1]", "[::ffff:169.254.169.254]", "[fe80::1]", "0.0.0.0",
                                  "[fd00::1]", "100.64.0.1"])
async def test_connect_to_private_literals_is_refused(proxy_net, host):
    p, net = await proxy_net({})
    out = await _send(p, _connect(host, 80))
    assert out.startswith(b"HTTP/1.1 403") and net.connected == [] and "blocked" in p.blocked


@pytest.mark.asyncio
async def test_dns_rebinding_cannot_change_the_connect_target(proxy_net):
    # First answer public, second private: we resolve ONCE per hop and dial that very IP.
    p, net = await proxy_net({"rebind.example": [["93.184.216.34"], ["127.0.0.1"]]})
    out1 = await _send(p, _connect("rebind.example"))
    assert out1.startswith(b"HTTP/1.1 200") and net.connected == [("93.184.216.34", 443)]
    # A later hop (browser re-requests) resolves again -> now private -> refused, never dialled.
    out2 = await _send(p, _connect("rebind.example"))
    assert out2.startswith(b"HTTP/1.1 403") and len(net.connected) == 1
    assert net.resolved == ["rebind.example", "rebind.example"]


@pytest.mark.asyncio
async def test_mixed_answers_with_any_private_address_are_refused(proxy_net):
    p, net = await proxy_net({"mixed.example": ["93.184.216.34", "10.0.0.1"]})
    assert (await _send(p, _connect("mixed.example"))).startswith(b"HTTP/1.1 403") and net.connected == []


@pytest.mark.asyncio
async def test_hostname_resolving_to_mapped_v4_loopback_refused(proxy_net):
    p, net = await proxy_net({"evil.example": ["::ffff:127.0.0.1"]})
    assert (await _send(p, _connect("evil.example"))).startswith(b"HTTP/1.1 403") and net.connected == []


@pytest.mark.asyncio
async def test_redirect_chain_each_hop_is_checked(proxy_net):
    # public -> 302 http://127.0.0.1 -> 302 http://169.254.169.254: the browser re-enters the proxy per hop.
    p, net = await proxy_net({"a.example": ["93.184.216.34"], "b.example": ["93.184.216.35"]})
    assert (await _send(p, _connect("a.example"))).startswith(b"HTTP/1.1 200")
    assert (await _send(p, _connect("b.example"))).startswith(b"HTTP/1.1 200")
    assert (await _send(p, b"GET http://127.0.0.1/admin HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")).startswith(b"HTTP/1.1 403")
    assert (await _send(p, b"GET http://169.254.169.254/latest/meta-data/ HTTP/1.1\r\nHost: x\r\n\r\n")).startswith(b"HTTP/1.1 403")
    assert [c[0] for c in net.connected] == ["93.184.216.34", "93.184.216.35"]


@pytest.mark.asyncio
async def test_plain_http_is_forwarded_origin_form_to_pinned_ip(proxy_net):
    p, net = await proxy_net({"pub.example": ["93.184.216.34"]})
    await _send(p, b"GET http://pub.example/a?b=1 HTTP/1.1\r\nHost: pub.example\r\nProxy-Connection: keep-alive\r\n"
                   b"Connection: keep-alive\r\nUser-Agent: t\r\n\r\n")
    sent = bytes(net.sent).decode()
    assert net.connected == [("93.184.216.34", 80)]
    assert sent.startswith("GET /a?b=1 HTTP/1.1\r\n") and "Connection: close" in sent
    assert "Proxy-Connection" not in sent and "keep-alive" not in sent.lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("line", [b"GET ws://127.0.0.1/sock HTTP/1.1", b"GET file:///etc/passwd HTTP/1.1",
                                  b"GET ftp://pub.example/x HTTP/1.1", b"GET /relative HTTP/1.1"])
async def test_non_http_schemes_and_relative_targets_refused(proxy_net, line):
    p, net = await proxy_net({"pub.example": ["93.184.216.34"]})
    assert (await _send(p, line + b"\r\n\r\n")).startswith(b"HTTP/1.1 403") and net.connected == []


@pytest.mark.asyncio
async def test_websocket_to_loopback_goes_through_connect_and_is_refused(proxy_net):
    p, net = await proxy_net({})
    assert (await _send(p, _connect("127.0.0.1", 7865))).startswith(b"HTTP/1.1 403")   # the hub's own port


@pytest.mark.asyncio
async def test_garbage_and_oversize_requests_do_not_crash_the_proxy(proxy_net):
    p, net = await proxy_net({"pub.example": ["93.184.216.34"]})
    await _send(p, b"\x00\x01garbage\r\n\r\n")
    await _send(p, b"CONNECT :::: HTTP/1.1\r\n\r\n")
    await _send(p, b"CONNECT pub.example:notaport HTTP/1.1\r\n\r\n")
    assert (await _send(p, _connect("pub.example"))).startswith(b"HTTP/1.1 200")


@pytest.mark.asyncio
async def test_unresolvable_host_refused(proxy_net):
    async def boom(host, port):
        raise OSError("no such host")
    p, net = await proxy_net({})
    p._resolve = boom
    assert (await _send(p, _connect("nx.example"))).startswith(b"HTTP/1.1 403") and net.connected == []


@pytest.mark.asyncio
async def test_guard_has_no_allow_cache_and_rechecks_every_request(monkeypatch):
    calls = []

    async def fake_check(url):
        calls.append(url)
        return None
    monkeypatch.setattr(browse.web_fetch, "check_url", fake_check)
    g = browse._Guard()
    for _ in range(3):
        assert await g.error_for("https://pub.example/x") is None
    assert len(calls) == 3
    for bad in ("ws://127.0.0.1/x", "wss://pub.example/x", "ftp://a/b", "file:///c", "chrome://gpu", "view-source:http://a"):
        assert "blocked scheme" in await g.error_for(bad)


@pytest.mark.asyncio
async def test_real_chromium_cannot_reach_loopback_through_the_proxy(monkeypatch):
    """End to end (needs Playwright + Chromium; skipped otherwise): bypassing the up-front
    check, the browser itself still cannot reach a loopback server -- the proxy refuses."""
    pytest.importorskip("playwright")
    monkeypatch.delenv("IRIS_FETCH_ALLOW_PRIVATE", raising=False)
    hits = []

    async def handler(r, w):
        hits.append(1)
        w.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nhi")
        await w.drain()
        w.close()
    srv = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    try:
        try:
            res = await browse._render_page(f"http://127.0.0.1:{port}/", want="text", wait_for=None, max_chars=500)
        except RuntimeError as e:
            if "not installed" in str(e):
                pytest.skip("chromium not installed")
            raise
    finally:
        srv.close()
    assert hits == [] and "blocked" in res
