"""A fake Ollama for reliability tests: an httpx transport that simulates model residency,
slow loads, a wedged swap (no bytes for a non-resident model while the resident one still
answers), a fully wedged server, and records every load/unload so tests can assert ordering
and that loads never overlap. Nothing here talks to a real Ollama."""
import asyncio
import json

import httpx

GB = 1024 ** 3


class _Body(httpx.AsyncByteStream):
    def __init__(self, objs):
        self.objs = objs

    async def __aiter__(self):
        for o in self.objs:
            yield (json.dumps(o) + "\n").encode()

    async def aclose(self):
        pass


class FakeOllama(httpx.AsyncBaseTransport):
    def __init__(self, sizes=None, resident=None, total_gb=16, load_s=0.0):
        self.sizes = dict(sizes or {})                  # model -> bytes
        self.resident = dict.fromkeys(resident or [])   # insertion-ordered set
        self.total = total_gb * GB
        self.load_s = load_s                            # seconds a load takes
        self.wedged_swap = False                        # loads of non-resident models hang forever
        self.wedged_all = False                         # EVERYTHING hangs (server unresponsive)
        self.log = []                                   # ("load"|"unload"|"chat"|"canary", model)
        self.loads_in_flight = 0
        self.max_loads_in_flight = 0
        self.cancelled = []                             # models whose request was cancelled mid-flight
        self.chat_bodies = []                           # every /api/chat request body (options.num_gpu, images, ...)
        self.chat_script = None                         # callable(body) -> reply text, or an exception to raise

    # ---- helpers
    def _used(self):
        return sum(self.sizes.get(m, 0) for m in self.resident)

    def _make_room(self, model):
        while self.resident and self._used() + self.sizes.get(model, 0) > self.total:
            self.resident.pop(next(iter(self.resident)))  # Ollama evicts on its own

    async def _load(self, model):
        if model in self.resident:
            return
        self.loads_in_flight += 1
        self.max_loads_in_flight = max(self.max_loads_in_flight, self.loads_in_flight)
        self.log.append(("load", model))
        try:
            if self.wedged_swap:
                await asyncio.sleep(3600)
            await asyncio.sleep(self.load_s)
            self._make_room(model)
            self.resident[model] = None
        except asyncio.CancelledError:
            self.cancelled.append(model)
            raise
        finally:
            self.loads_in_flight -= 1

    async def handle_async_request(self, request):
        # A real transport enforces httpx's read timeout while waiting for response headers.
        read = (request.extensions.get("timeout") or {}).get("read")
        try:
            return await asyncio.wait_for(self._handle(request), read)
        except asyncio.TimeoutError:
            raise httpx.ReadTimeout("fake read timeout", request=request) from None

    async def _handle(self, request):
        if self.wedged_all:
            await asyncio.sleep(3600)
        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        if path == "/api/version":
            return httpx.Response(200, json={"version": "0.0-fake"})
        if path == "/api/ps":
            return httpx.Response(200, json={"models": [
                {"name": m, "size_vram": self.sizes.get(m, 0), "context_length": 4096}
                for m in self.resident]})
        if path == "/api/tags":
            return httpx.Response(200, json={"models": [
                {"name": m, "size": s} for m, s in self.sizes.items()]})
        if path == "/api/generate":
            model = body["model"]
            if body.get("keep_alive") == 0:
                self.log.append(("unload", model))
                self.resident.pop(model, None)
                return httpx.Response(200, json={"done": True})
            if model in self.resident:
                self.log.append(("canary" if body.get("prompt") else "warm", model))
            else:
                await self._load(model)
            return httpx.Response(200, json={"response": "", "done": True})
        if path == "/api/chat":
            model = body["model"]
            await self._load(model)
            self.log.append(("chat", model))
            self.chat_bodies.append(body)
            content = f"hello from {model}"
            if self.chat_script is not None:
                out = self.chat_script(body)
                if isinstance(out, BaseException):
                    raise out
                content = out
            return httpx.Response(200, stream=_Body([
                {"message": {"role": "assistant", "content": content}, "done": True,
                 "done_reason": "stop"}]))
        return httpx.Response(404, json={"error": path})
