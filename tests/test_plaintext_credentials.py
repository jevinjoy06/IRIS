"""A plaintext credential file is retired only into a store that persists and returns the value.
Temp files and database, in-memory or temp-folder secrets, no OS credential store."""
import json
import sys
import types
from pathlib import Path

import pytest

from hub.connectors import secrets
from hub.connectors.google.account import GoogleAccount
from hub.connectors.google.store import FileSecretStore, MemorySecretStore

VALUE = "fake-refresh-token-0000"
PLAIN = json.dumps({"refresh_token": VALUE, "client_id": "fake", "client_secret": "fake"})


@pytest.fixture(autouse=True)
def fresh_secrets(monkeypatch):
    monkeypatch.delenv("IRIS_ISOLATED", raising=False)
    secrets.set_backend(None)
    yield
    secrets.set_backend(None)


def legacy(tmp_path, text=PLAIN) -> Path:
    p = tmp_path / "token.json"
    p.write_text(text, encoding="utf-8")
    return p


# ------------------------------------------------------------------ plaintext outlives a store that is not persistent
class Undeclared(secrets.MemoryBackend):
    """A backend written later that says nothing about persistence."""
    name = "undeclared"
    persistent = None


@pytest.mark.parametrize("make", [secrets.MemoryBackend, Undeclared])
def test_migration_does_nothing_unless_the_backend_says_it_is_persistent(tmp_path, make):
    backend = make()
    secrets.set_backend(backend)
    f = legacy(tmp_path)
    assert secrets.migrate_plaintext("google", "token", f) == "kept"
    assert f.read_text(encoding="utf-8") == PLAIN and backend.data == {}
    assert secrets.get_migrating("google", "token", f) == PLAIN          # still readable, still on disk
    assert f.read_text(encoding="utf-8") == PLAIN


def test_migration_keeps_the_plaintext_on_an_isolated_hub_even_with_secret_files(monkeypatch, tmp_path):
    monkeypatch.setenv("IRIS_ISOLATED", "1")
    secrets.set_backend(secrets.FileBackend(tmp_path / "scratch"))
    f = legacy(tmp_path)
    assert secrets.migrate_plaintext("google", "token", f) == "kept"
    assert f.read_text(encoding="utf-8") == PLAIN and not (tmp_path / "scratch").exists()


def test_a_value_already_in_a_memory_backend_does_not_retire_the_file(tmp_path):
    secrets.set("google", "token", PLAIN)
    f = legacy(tmp_path)
    assert secrets.migrate_plaintext("google", "token", f) == "kept"
    assert f.read_text(encoding="utf-8") == PLAIN


def test_a_persistent_backend_still_migrates(tmp_path):
    secrets.set_backend(secrets.FileBackend(tmp_path / "s"))
    f = legacy(tmp_path)
    assert secrets.migrate_plaintext("google", "token", f) == "migrated"
    assert VALUE not in f.read_text(encoding="utf-8") and secrets.get("google", "token") == PLAIN


def test_a_file_holding_another_credential_than_the_store_is_not_retired(tmp_path):
    secrets.set_backend(secrets.FileBackend(tmp_path / "s"))
    secrets.set("google", "token", json.dumps({"refresh_token": "an-older-token-1111"}))
    f = legacy(tmp_path)
    assert secrets.migrate_plaintext("google", "token", f) == "kept"      # the file is the only copy of its value
    assert f.read_text(encoding="utf-8") == PLAIN


def test_the_same_credential_in_another_shape_counts_as_already_stored(tmp_path):
    secrets.set_backend(secrets.FileBackend(tmp_path / "s"))
    secrets.set("google", "token", json.dumps({"refresh_token": VALUE, "issued_at": 1.0}))
    f = legacy(tmp_path)
    assert secrets.migrate_plaintext("google", "token", f) == "already"
    assert VALUE not in f.read_text(encoding="utf-8")


@pytest.mark.parametrize("destination", [secrets.MemoryBackend(), MemorySecretStore(), object()])
def test_the_only_stub_writer_refuses_a_destination_that_is_not_persistent(tmp_path, destination):
    f = legacy(tmp_path)
    with pytest.raises(secrets.SecretError):
        secrets.retire_plaintext(f, {"migrated_to_secret_store": "x"}, destination)
    assert f.read_text(encoding="utf-8") == PLAIN


@pytest.mark.parametrize("isolated", [False, True])
def test_google_account_leaves_the_token_file_alone_with_a_store_that_forgets(monkeypatch, tmp_path, isolated):
    if isolated:
        monkeypatch.setenv("IRIS_ISOLATED", "1")
    f = legacy(tmp_path)
    store = FileSecretStore(tmp_path / "scratch.json") if isolated else MemorySecretStore()
    account = GoogleAccount(tmp_path, store=store)
    try:
        assert account.migrate_legacy_token() is False
        assert f.read_text(encoding="utf-8") == PLAIN
        account.disconnect()
        assert f.read_text(encoding="utf-8") == PLAIN                     # never copied, so never deleted
    finally:
        account.close()


def test_google_account_migrates_into_a_persistent_store_and_disconnect_removes_the_file(tmp_path, monkeypatch):
    monkeypatch.setenv("IRIS_LOCAL_ONLY", "1")                            # disconnect: no revoke call
    f = legacy(tmp_path)
    account = GoogleAccount(tmp_path, store=FileSecretStore(tmp_path / "secrets.json"))
    try:
        assert VALUE not in f.read_text(encoding="utf-8") and account.is_connected()
        account.disconnect()
        assert not f.exists()
    finally:
        account.close()


def test_google_account_keeps_the_file_when_the_store_does_not_return_the_value(tmp_path):
    class Dropping(MemorySecretStore):
        persistent = True

        def set(self, key, value):
            pass

    f = legacy(tmp_path)
    account = GoogleAccount(tmp_path, store=Dropping())
    try:
        assert account.migrate_legacy_token() is False and f.read_text(encoding="utf-8") == PLAIN
    finally:
        account.close()


def test_credential_manager_keeps_the_old_value_when_the_oversize_write_fails(monkeypatch, tmp_path):
    class Full(secrets.FileBackend):
        def set(self, connector_id, key, value):
            raise OSError("disk full")

    deleted = []
    backend = secrets.CredManBackend(fallback=Full(tmp_path / "s"))
    monkeypatch.setattr(backend, "_delete_cred", lambda c, k: deleted.append(k) or True)
    with pytest.raises(OSError):
        backend.set("google", "token", "x" * (secrets.CRED_BLOB_MAX + 1))
    assert deleted == []


def test_the_client_keeps_a_credential_file_when_the_keyring_silently_drops_the_write(monkeypatch, tmp_path):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "clients" / "laptop"))
    import oauth_client
    null = types.ModuleType("keyring")                      # keyring's "null" backend: accepts and forgets
    null.get_password = null.set_password = null.delete_password = lambda *a: None
    monkeypatch.setitem(sys.modules, "keyring", null)
    store = oauth_client.CredentialStore("ws://127.0.0.1:9/ws", "client", directory=tmp_path)
    store.path.write_text(json.dumps({"refresh_token": "older-1111"}), encoding="utf-8")
    store.save({"refresh_token": VALUE})
    assert store.load() == {"refresh_token": VALUE}
    assert json.loads(store.path.read_text(encoding="utf-8")) == {"refresh_token": VALUE}


@pytest.mark.parametrize("refuses", [True, False], ids=["write-raises", "write-ignored"])
def test_the_client_reads_the_new_credential_when_the_keyring_keeps_an_older_one(monkeypatch, tmp_path, refuses):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "clients" / "laptop"))
    import oauth_client
    held = {"value": json.dumps({"refresh_token": "older-1111"})}

    def write(service, key, value):
        if refuses:
            raise OSError("the keyring is locked")

    def forbidden(service, key):
        raise OSError("the keyring is locked")                # the old entry cannot be removed either

    stuck = types.ModuleType("keyring")
    stuck.get_password, stuck.set_password, stuck.delete_password = lambda s, k: held["value"], write, forbidden
    monkeypatch.setitem(sys.modules, "keyring", stuck)
    store = oauth_client.CredentialStore("ws://127.0.0.1:9/ws", "client", directory=tmp_path)
    assert store.load() == {"refresh_token": "older-1111"}    # no file yet: the keyring is the store
    store.save({"refresh_token": VALUE})
    assert store.load() == {"refresh_token": VALUE}
    stuck.set_password = lambda s, k, v: held.update(value=v)  # the keyring works again
    store.save({"refresh_token": "newest-2222"})
    assert not store.path.exists() and store.load() == {"refresh_token": "newest-2222"}
