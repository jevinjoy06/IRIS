"""Serve the built IRIS client (clients/laptop/dist) at /app/ so a phone can open and install it as a PWA.

Only static files: no secrets live in them and no auth is attached (the API and WebSocket keep their own auth).
The headers are the point of this module:
  - manifest.webmanifest as application/manifest+json (iOS/Chrome ignore it otherwise)
  - sw.js: always revalidated, and Service-Worker-Allowed pinned to /app/ so the worker can never claim wider scope
  - index.html / offline.html: no-cache so a rebuild is picked up on the next open
  - assets/*: content-hashed by the build, so immutable
  - nosniff + no-referrer everywhere
iOS only runs service workers (and lets you add to Home Screen as a real app) over HTTPS: see docs/runbooks/ios-install.md.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

from fastapi import FastAPI
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

log = logging.getLogger("hub.webapp")

MOUNT = "/app"
# The page sits next to a durable credential path: no inline script, no foreign connections (F11). Inline *styles*
# stay (React style attributes); ws/wss to this same origin is covered by 'self' on Safari 15.4+.
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; "
       "img-src 'self' data: blob:; font-src 'self' data:; media-src 'self' blob:; worker-src 'self'; "
       "manifest-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
_DEFAULT = Path(__file__).resolve().parent.parent / "clients" / "laptop" / "dist"


def client_dist() -> Path | None:
    """The built client directory, or None when there is no build to serve."""
    raw = os.environ.get("IRIS_CLIENT_DIST", "").strip()
    path = Path(raw) if raw else _DEFAULT
    return path if (path / "index.html").is_file() else None


class ShellFiles(StaticFiles):
    """StaticFiles with the cache/MIME/scope headers a PWA shell needs."""

    async def get_response(self, path: str, scope: Scope):
        resp = await super().get_response(path, scope)
        name = path.replace("\\", "/").lstrip("/")
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Content-Security-Policy"] = CSP
        if name == "sw.js":
            resp.headers["Content-Type"] = "text/javascript; charset=utf-8"
            resp.headers["Cache-Control"] = "no-cache"
            resp.headers["Service-Worker-Allowed"] = MOUNT + "/"
        elif name == "manifest.webmanifest":
            resp.headers["Content-Type"] = "application/manifest+json"
            resp.headers["Cache-Control"] = "no-cache"
        elif name.startswith("assets/"):
            resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        elif resp.status_code == 200:
            resp.headers["Cache-Control"] = "no-cache"
        return resp


def mount(app: FastAPI, dist: Path | None = None) -> bool:
    """Mount the client at /app/. Returns False (and mounts nothing) when there is no build."""
    path = dist if dist is not None else client_dist()
    if path is None or not (Path(path) / "index.html").is_file():
        log.info("web client not mounted: no build (run `npm run build` in clients/laptop or set IRIS_CLIENT_DIST)")
        return False
    app.mount(MOUNT, ShellFiles(directory=str(path), html=True), name="webapp")
    return True
