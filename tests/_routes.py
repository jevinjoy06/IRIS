"""Version-proof route walker for the route/auth-guard tests.

FastAPI < 0.16x keeps every included route flat in ``app.routes``; newer releases keep an ``_IncludedRouter``
wrapper per ``include_router`` call and compute the effective (prefixed, dependency-merged) route lazily.
``iter_routes`` yields one ``RouteInfo`` per concrete route under both layouts, recursing into wrappers and
Mounts. It never skips a node it does not understand (it raises), so a security guard built on it cannot pass
vacuously; ``tests/test_routes_walker.py`` pins a minimum route count and known routes.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterator

from fastapi.routing import APIRoute
from starlette.routing import Mount, Route, WebSocketRoute


@dataclass
class RouteInfo:
    path: str
    methods: set          # empty for websocket routes
    dependant: Any        # effective Dependant (include-level dependencies merged in); None for plain Routes
    endpoint: Any
    name: str
    is_api: bool          # an APIRoute-style route (has a dependant)

    @property
    def dependency_calls(self) -> list:
        return [d.call for d in self.dependant.dependencies] if self.dependant is not None else []


def _from_flat(r: Any, prefix: str = "") -> RouteInfo:
    return RouteInfo(prefix + r.path, set(getattr(r, "methods", None) or ()), getattr(r, "dependant", None),
                     getattr(r, "endpoint", None), getattr(r, "name", "") or "", isinstance(r, APIRoute))


def iter_routes(app_or_router: Any, _prefix: str = "") -> Iterator[RouteInfo]:
    for r in app_or_router.routes:
        if hasattr(r, "effective_route_contexts"):          # fastapi's _IncludedRouter wrapper
            for ctx in r.effective_route_contexts():
                orig = ctx.original_route
                yield RouteInfo(_prefix + ctx.path, set(ctx.methods or ()), ctx.dependant,
                                ctx.endpoint or getattr(orig, "endpoint", None), ctx.name or "",
                                ctx.dependant is not None)
        elif isinstance(r, Mount):
            yield RouteInfo(_prefix + r.path, set(), None, None, r.name or "", False)
            sub = getattr(r, "routes", None)
            if sub:
                yield from iter_routes(r, _prefix + r.path.rstrip("/"))
        elif isinstance(r, (APIRoute, Route, WebSocketRoute)) or hasattr(r, "path"):
            yield _from_flat(r, _prefix)
        else:
            raise TypeError(f"iter_routes does not understand {type(r).__name__}; refusing to skip it")


def api_routes(app: Any) -> Iterator[RouteInfo]:
    """Only the dependant-carrying (APIRoute-equivalent) routes."""
    return (r for r in iter_routes(app) if r.is_api)
