"""Retriever seam for deep research.

This wave ships NO live retriever: ``Retriever`` is a protocol and the only implementations are
``FakeRetriever`` / ``RecordedRetriever`` (JSON fixtures), so nothing here touches the network. A real
adapter (Tavily, Brave, arXiv, ...) plugs in later through ``set_retriever`` and inherits the public-only
contract enforced by ``engine``: no cookies or auth, no logged-in or social hosts, no paywall or login-wall
text (a result flagged ``paywalled``/``login_wall`` or with status 401/402/403 is kept as a snippet only,
marked "not read").
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Protocol, Sequence

NOT_READ_STATUSES = frozenset({401, 402, 403, 407, 451})


@dataclass(frozen=True)
class RawResult:
    url: str
    title: str = ""
    snippet: str = ""
    text: str = ""
    status: int = 200
    paywalled: bool = False
    login_wall: bool = False

    @property
    def readable(self) -> bool:
        return self.status not in NOT_READ_STATUSES and not self.paywalled and not self.login_wall and 200 <= self.status < 300


class Retriever(Protocol):
    async def search(self, query: str, *, source_class: str, limit: int) -> Sequence[RawResult]: ...


_retriever: Retriever | None = None


def set_retriever(r: Retriever | None) -> None:
    global _retriever
    _retriever = r


def get_retriever() -> Retriever | None:
    return _retriever


class FakeRetriever:
    """Deterministic in-memory retriever. ``pages`` maps a lower-cased query substring to results.

    Records every call in ``calls`` (query, source_class) so tests can assert what would have gone out.
    """

    def __init__(self, pages: Mapping[str, Sequence[RawResult]] | None = None, *, fail: Exception | None = None) -> None:
        self.pages = {k.lower(): list(v) for k, v in (pages or {}).items()}
        self.calls: list[tuple[str, str]] = []
        self.fail = fail

    async def search(self, query: str, *, source_class: str, limit: int) -> list[RawResult]:
        self.calls.append((query, source_class))
        if self.fail:
            raise self.fail
        q = query.lower()
        out: list[RawResult] = []
        for key, results in self.pages.items():
            if key in q:
                out += results
        return out[:limit]


class RecordedRetriever(FakeRetriever):
    """Fake retriever loaded from a JSON fixture: ``{"<query substring>": [{"url":..., "title":..., ...}]}``."""

    def __init__(self, path: str | Path) -> None:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        super().__init__({k: [RawResult(**r) for r in v] for k, v in data.items()})
