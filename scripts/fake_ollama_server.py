#!/usr/bin/env python3
"""A standalone fake Ollama for staging/dev hubs: deterministic, no GPU, loopback only.

    python scripts/fake_ollama_server.py [--port 11535] [--seed 42] [--model fake-model]

Point a hub at it with OLLAMA_BASE_URL=http://127.0.0.1:11535/v1 (what scripts/staging_autodeploy.py writes into
the staging .env). Serves the OpenAI-compatible /v1/chat/completions (plain + SSE stream, tool calls) and the
native /api/{tags,ps,generate,chat}. Replies depend only on (seed, last user message), so runs repeat.

Scripted tool turn: a user message of the form  `tool:<name> {"json": "args"}`  makes the first answer a tool call;
once a role=tool message follows, the answer is a plain "done" text. Anything else gets an echo reply.
Never binds a non-loopback address and refuses port 11434 (the real Ollama). Standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REAL_OLLAMA_PORT = 11434
TOOL_RE = re.compile(r"^tool:([A-Za-z_][\w]*)\s*(\{.*\})?\s*$", re.S)


def _text_of(content) -> str:
    if isinstance(content, list):  # OpenAI content parts
        return " ".join(p.get("text", "") for p in content if isinstance(p, dict))
    return content or ""


def decide(seed: int, messages: list[dict]) -> dict:
    """-> {"text": str} or {"tool": name, "args": dict}. Pure function of (seed, messages)."""
    last = messages[-1] if messages else {}
    if last.get("role") == "tool":
        return {"text": "done"}
    user = next((_text_of(m.get("content")) for m in reversed(messages) if m.get("role") == "user"), "")
    m = TOOL_RE.match(user.strip())
    if m:
        try:
            return {"tool": m.group(1), "args": json.loads(m.group(2) or "{}")}
        except ValueError:
            return {"text": "fake brain: bad tool args"}
    tag = hashlib.sha256(f"{seed}:{user}".encode()).hexdigest()[:6]
    return {"text": f"[fake-brain {tag}] You said: {user[:200]}"}


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr, seed: int, model: str):
        super().__init__(addr, Handler)
        self.seed, self.model = seed, model
        self.requests: list[str] = []


class Handler(BaseHTTPRequestHandler):
    server: Server

    def log_message(self, *_a):  # quiet
        pass

    # ---- plumbing
    def _json(self, obj, code: int = 200) -> None:
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return {}

    def _model_row(self) -> dict:
        return {"name": self.server.model, "model": self.server.model, "size": 1, "size_vram": 1,
                "digest": "fake", "details": {"family": "fake"}, "expires_at": "2099-01-01T00:00:00Z"}

    # ---- routes
    def do_GET(self):  # noqa: N802
        self.server.requests.append(f"GET {self.path}")
        if self.path in ("/", "/api/version"):
            return self._json({"version": "0.0.0-fake"})
        if self.path == "/api/tags":
            return self._json({"models": [self._model_row()]})
        if self.path == "/api/ps":
            return self._json({"models": [self._model_row()]})
        if self.path in ("/v1/models", "/models"):
            return self._json({"object": "list", "data": [{"id": self.server.model, "object": "model"}]})
        self._json({"error": "not found"}, 404)

    def do_POST(self):  # noqa: N802
        self.server.requests.append(f"POST {self.path}")
        body = self._body()
        if self.path == "/v1/chat/completions":
            return self._openai_chat(body)
        if self.path == "/api/chat":
            d = decide(self.server.seed, body.get("messages", []))
            msg = {"role": "assistant", "content": d.get("text", "")}
            if "tool" in d:
                msg["tool_calls"] = [{"function": {"name": d["tool"], "arguments": d["args"]}}]
            return self._json({"model": self.server.model, "message": msg, "done": True})
        if self.path == "/api/generate":
            d = decide(self.server.seed, [{"role": "user", "content": body.get("prompt", "")}])
            return self._json({"model": self.server.model, "response": d.get("text", ""), "done": True})
        self._json({"error": "not found"}, 404)

    def _openai_chat(self, body: dict) -> None:
        d = decide(self.server.seed, body.get("messages", []))
        cid, created, model = "chatcmpl-fake", int(time.time()), body.get("model") or self.server.model
        tool_calls = None
        if "tool" in d and body.get("tools"):
            tool_calls = [{"index": 0, "id": "call_fake_1", "type": "function",
                           "function": {"name": d["tool"], "arguments": json.dumps(d["args"])}}]
        text = d.get("text", "") if tool_calls is None else ""
        finish = "tool_calls" if tool_calls else "stop"
        if not body.get("stream"):
            msg = {"role": "assistant", "content": text or None}
            if tool_calls:
                msg["tool_calls"] = [{k: v for k, v in tool_calls[0].items() if k != "index"}]
            return self._json({"id": cid, "object": "chat.completion", "created": created, "model": model,
                               "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
                               "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

        def chunk(delta: dict, fin=None) -> None:
            ev = {"id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                  "choices": [{"index": 0, "delta": delta, "finish_reason": fin}]}
            self.wfile.write(f"data: {json.dumps(ev)}\n\n".encode())
            self.wfile.flush()

        chunk({"role": "assistant", "content": ""})
        if tool_calls:
            chunk({"tool_calls": tool_calls})
        else:
            for word in re.findall(r"\S+\s*", text):
                chunk({"content": word})
        chunk({}, finish)
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


def serve(port: int = 0, seed: int = 42, model: str = "fake-model") -> Server:
    """Start on 127.0.0.1 in a daemon thread (port 0 = any free port) and return the server."""
    if port == REAL_OLLAMA_PORT:
        raise ValueError("refusing to bind 11434: that is the real Ollama's port")
    srv = Server(("127.0.0.1", port), seed, model)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=11535)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--model", default="fake-model")
    a = ap.parse_args(argv)
    try:
        srv = Server(("127.0.0.1", a.port), a.seed, a.model) if a.port != REAL_OLLAMA_PORT else None
    except OSError as exc:
        print(f"cannot bind 127.0.0.1:{a.port}: {exc}", file=sys.stderr)
        return 1
    if srv is None:
        print("refusing to bind 11434: that is the real Ollama's port", file=sys.stderr)
        return 2
    print(f"fake Ollama on http://127.0.0.1:{a.port} (seed {a.seed}); Ctrl+C to stop", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
