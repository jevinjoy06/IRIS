"""Shared pytest fixtures for the Microsoft connector tests (import them into a test module)."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

import pytest
import pytest_asyncio

from hub.connectors.microsoft import connector as ms_connector
from hub.connectors.microsoft import policy
from hub.connectors.microsoft.auth import MemorySecrets, MicrosoftAuth
from hub.connectors.microsoft.connector import MicrosoftConnector
from tests.fakes.graph_fake import FakeMicrosoft

ALL_CAPS = ("mail_read", "mail_write", "mail_send", "calendar_read", "calendar_write", "tasks_read", "tasks", "files_read",
            "files_write")
READ_CAPS = ("mail_read", "calendar_read", "files_read", "tasks_read")


async def nosleep(_s: float) -> None:
    await asyncio.sleep(0)


@dataclass
class MS:
    fake: FakeMicrosoft
    conn: MicrosoftConnector
    secrets: MemorySecrets

    async def connect(self, caps=ALL_CAPS) -> dict:
        flow = await self.conn.begin_connect(caps)
        return await self.conn.finish_connect(flow, sleep=nosleep)


def build(monkeypatch) -> MS:
    fake = FakeMicrosoft()
    for k, v in fake.env().items():
        monkeypatch.setenv(k, v)
    secrets = MemorySecrets()
    conn = MicrosoftConnector(auth=MicrosoftAuth(secrets, transport=fake.transport), transport=fake.transport,
                              sleep=nosleep)
    ms_connector.set_connector(conn)
    policy.clear_ctx()
    return MS(fake, conn, secrets)


@pytest.fixture
def ms(monkeypatch):
    m = build(monkeypatch)
    yield m
    ms_connector.set_connector(None)


@pytest_asyncio.fixture
async def ms_all(ms):
    await ms.connect(ALL_CAPS)
    return ms


@pytest_asyncio.fixture
async def ms_read(ms):
    await ms.connect(READ_CAPS)
    return ms
