"""Test environment: a connected GoogleAccount wired to the FakeGoogle, no network, no real files."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from hub.connectors.google import config as cfg
from hub.connectors.google.account import GoogleAccount
from hub.connectors.google.store import MemorySecretStore
from tests.fakes.google_fake import Clock, FakeGoogle

ALL_CAPS = list(cfg.CAPABILITIES)


@dataclass
class Env:
    fake: FakeGoogle
    account: GoogleAccount
    clock: Clock
    dir: Path
    store: MemorySecretStore
    sleeps: list = field(default_factory=list)

    def connect(self, caps: list[str] | None = None, *, drop_scopes: tuple[str, ...] = ()) -> dict:
        sess = self.account.begin_connect(caps if caps is not None else ALL_CAPS, listen=False)
        return self.account.finish_paste(self.fake.authorize(sess.url, drop_scopes=drop_scopes))


def write_client_secret(directory: Path, fake: FakeGoogle) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "client_secret.json").write_text(json.dumps(
        {"installed": {"client_id": fake.client_id, "client_secret": fake.client_secret,
                       "auth_uri": "x", "token_uri": "x"}}), encoding="utf-8")


def make_env(tmp_path: Path, *, connect: bool | list[str] = True, refresh_ttl: float | None = FakeGoogle.TESTING_REFRESH_TTL) -> Env:
    clock = Clock()
    fake = FakeGoogle(clock, refresh_ttl=refresh_ttl)
    d = tmp_path / "google"
    write_client_secret(d, fake)
    store = MemorySecretStore()
    sleeps: list = []
    acct = GoogleAccount(d, store=store, endpoints=cfg.Endpoints.for_base("https://fake.google"),
                         transport=fake.transport(), clock=clock.now, sleep=sleeps.append, rps=1000, burst=1000)
    env = Env(fake, acct, clock, d, store, sleeps)
    if connect:
        env.connect(None if connect is True else connect)
    return env
