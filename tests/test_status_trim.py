"""QW-11b: /status is trimmed for unauthenticated callers once IRIS_TOKEN is set."""
import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.no_auto_auth

TOKEN = "s3cret-token-value-0123456789abcdef0123456789"
REMOTE = ("100.64.0.7", 50000)
SENSITIVE = {"model", "roles", "ollama_url", "connected_clients"}


@pytest.fixture
def app(temp_db):
    from hub.server import app as hub_app
    return hub_app


def test_unauthenticated_gets_version_only(app, monkeypatch):
    monkeypatch.setenv("IRIS_TOKEN", TOKEN)
    body = TestClient(app, client=REMOTE).get("/status").json()
    assert {"version", "protocol", "min_client_version"} <= set(body)
    assert not SENSITIVE & set(body)
    assert set(body["ollama"]) == {"status"}


def test_bearer_gets_full_status(app, monkeypatch):
    monkeypatch.setenv("IRIS_TOKEN", TOKEN)
    body = TestClient(app, client=REMOTE).get("/status", headers={"Authorization": f"Bearer {TOKEN}"}).json()
    assert SENSITIVE <= set(body)


def test_wrong_bearer_is_trimmed(app, monkeypatch):
    monkeypatch.setenv("IRIS_TOKEN", TOKEN)
    body = TestClient(app, client=REMOTE).get("/status", headers={"Authorization": "Bearer nope"}).json()
    assert not SENSITIVE & set(body)


def test_dev_mode_without_token_unchanged(app, monkeypatch):
    monkeypatch.delenv("IRIS_TOKEN", raising=False)
    assert SENSITIVE <= set(TestClient(app).get("/status").json())
