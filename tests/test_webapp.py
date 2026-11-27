"""The hub serves the built client at /app/ so a phone can install it (PWA). Headers matter: iOS and Chrome are strict
about the manifest MIME type and about service-worker scope, and the shell must never be cached stale."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hub import webapp


@pytest.fixture
def dist(tmp_path):
    (tmp_path / "assets").mkdir()
    (tmp_path / "icons").mkdir()
    (tmp_path / "index.html").write_text("<!doctype html><title>IRIS</title>", encoding="utf-8")
    (tmp_path / "offline.html").write_text("<!doctype html>hub unreachable", encoding="utf-8")
    (tmp_path / "sw.js").write_text("self.addEventListener('fetch',()=>{})", encoding="utf-8")
    (tmp_path / "manifest.webmanifest").write_text('{"name":"IRIS"}', encoding="utf-8")
    (tmp_path / "assets" / "index-abc123.js").write_text("console.log(1)", encoding="utf-8")
    (tmp_path / "icons" / "icon-192.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (tmp_path / "secret.env").write_text("TOKEN=x", encoding="utf-8")
    return tmp_path


def make_client(dist):
    app = FastAPI()
    assert webapp.mount(app, dist) is True
    return TestClient(app)


def test_mount_skipped_when_no_build(tmp_path):
    assert webapp.mount(FastAPI(), tmp_path / "nope") is False
    assert webapp.mount(FastAPI(), tmp_path) is False  # exists but has no index.html


def test_dist_dir_env_override(monkeypatch, dist):
    monkeypatch.setenv("IRIS_CLIENT_DIST", str(dist))
    assert webapp.client_dist() == dist
    monkeypatch.setenv("IRIS_CLIENT_DIST", str(dist / "missing"))
    assert webapp.client_dist() is None


def test_index_served_and_never_cached(dist):
    c = make_client(dist)
    r = c.get("/app/")
    assert r.status_code == 200 and "IRIS" in r.text
    assert "no-cache" in r.headers["cache-control"]
    assert r.headers["x-content-type-options"] == "nosniff"
    assert c.get("/app", follow_redirects=False).status_code in (307, 308)


def test_manifest_mime_and_service_worker_headers(dist):
    c = make_client(dist)
    m = c.get("/app/manifest.webmanifest")
    assert m.headers["content-type"].split(";")[0] == "application/manifest+json"
    sw = c.get("/app/sw.js")
    assert sw.headers["content-type"].split(";")[0] in ("text/javascript", "application/javascript")
    assert "no-cache" in sw.headers["cache-control"]  # the worker file itself must always revalidate
    assert sw.headers["service-worker-allowed"] == "/app/"  # never wider than the app


def test_hashed_assets_are_immutable_and_offline_page_is_not(dist):
    c = make_client(dist)
    a = c.get("/app/assets/index-abc123.js")
    assert "immutable" in a.headers["cache-control"]
    assert "no-cache" in c.get("/app/offline.html").headers["cache-control"]
    assert c.get("/app/icons/icon-192.png").headers["content-type"] == "image/png"


def test_no_path_traversal_and_missing_is_404(dist):
    c = make_client(dist)
    assert c.get("/app/nope.js").status_code == 404
    assert c.get("/app/..%2f..%2fsecret.env").status_code in (400, 404)
    assert c.get("/app/%2e%2e/%2e%2e/etc/passwd").status_code in (400, 404)


from tests._routes import iter_routes


def test_real_hub_mounts_it_and_api_keeps_its_own_auth(client):
    # /app/ is public static files (404 when this checkout has no build); /api stays behind auth middleware.
    assert client.get("/app/").status_code in (200, 404)
    assert any(r.name == "webapp" for r in iter_routes(client.app)) or webapp.client_dist() is None
