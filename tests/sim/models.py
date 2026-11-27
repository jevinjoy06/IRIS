"""Model backends for the testbed (install with ``hub.models.set_backend``).

* ``ScriptedModel`` (stub mode): rules keyed by role + prompt pattern return JSON / tool calls deterministically.
* ``Cassette`` (recorded mode): replay of recorded results keyed by sha256 of the *normalized* messages
  (timestamps masked); a miss raises ``CassetteMiss``. ``record`` mode wraps an inner backend and saves.

Neither ever touches Ollama.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, AsyncIterator

from hub import models


class NoScriptedResponse(RuntimeError):
    """No rule matched a model call (the scenario forgot to script it)."""


class CassetteMiss(RuntimeError):
    """Replay found no recording for this request."""


def _decide_system() -> str:
    from hub.proactive import engine
    return engine.DECIDE_SYSTEM


def _text_of(messages: list[dict]) -> str:
    return "\n".join(str(m.get("content") or "") for m in messages)


# --------------------------------------------------------------------------- ScriptedModel

class ScriptedModel:
    """Rules: ``{"name"?: "decide"|<role>, "role"?, "when": {...}, "return": ..., "times"?: n}``.

    ``when`` keys (all must match): ``signal_key`` (a signal with that key is in the prompt), ``contains``
    (substring of the last user/prompt text), ``regex``, ``contains_any`` (list), ``context_contains`` (substring
    of the WHOLE conversation incl. the system prompt: how scenarios check what the model was told). ``name`` is matched against
    "decide" for the proactive decide call (chat_json with DECIDE_SYSTEM) or the call's role otherwise.
    ``return`` is a dict for ``chat_json``; for ``chat`` it is a string (content) or
    ``{"content", "tool_calls"}``. The first matching rule with remaining ``times`` wins.
    """

    def __init__(self, rules: "list[dict] | dict[str, list[dict]] | None" = None, *,
                 default: Any = None) -> None:
        self.rules: list[dict] = []
        if isinstance(rules, dict):
            for name, lst in rules.items():
                for r in lst:
                    self.rules.append({**r, "name": r.get("name", name)})
        else:
            self.rules = [dict(r) for r in (rules or [])]
        self.default = default
        self.calls: list[dict] = []

    # -- matching ---------------------------------------------------------------------------------------
    @staticmethod
    def _when_ok(when: dict, text: str, full: str = "") -> bool:
        if "context_contains" in when and str(when["context_contains"]).lower() not in (full or text).lower():
            return False
        if "signal_key" in when and not re.search(
                r'"key":\s*"' + re.escape(str(when["signal_key"])) + '"', text):
            return False
        if "contains" in when and str(when["contains"]).lower() not in text.lower():
            return False
        if "contains_any" in when and not any(str(c).lower() in text.lower() for c in when["contains_any"]):
            return False
        if "regex" in when and not re.search(when["regex"], text, re.I | re.S):
            return False
        return True

    def _match(self, name: str, role: str, text: str, full: str = "") -> Any:
        for rule in self.rules:
            rname = rule.get("name") or rule.get("role")
            if rname is not None and rname not in (name, role):
                continue
            if not self._when_ok(rule.get("when") or {}, text, full):
                continue
            left = rule.get("times")
            if left is not None:
                if left <= 0:
                    continue
                rule["times"] = left - 1
            return rule["return"]
        if self.default is not None:
            return self.default
        raise NoScriptedResponse(f"no scripted response for {name!r} (role {role}); prompt: {text[:200]!r}")

    def _record(self, kind: str, name: str, role: str, text: str) -> None:
        self.calls.append({"kind": kind, "name": name, "role": role, "text": text})

    # -- backend interface ------------------------------------------------------------------------------
    async def chat_json(self, role: str, prompt: str, *, system: str | None = None,
                        timeout: float = 60.0, background: bool = False) -> Any:
        name = "decide" if system and system == _decide_system() else role
        self._record("chat_json", name, role, prompt)
        out = self._match(name, role, prompt)
        if isinstance(out, str):
            return json.loads(out)
        return json.loads(json.dumps(out))  # a private copy

    async def chat(self, role: str, messages: list[dict], *, tools: list[dict] | None = None, think: Any = False,
                   fmt: Any = None, options: dict | None = None, timeout: float = 120.0,
                   skip: tuple[str, ...] = (), background: bool = False) -> models.ChatResult:
        text = _text_of(messages[-1:]) if messages else ""
        self._record("chat", role, role, _text_of(messages))
        out = self._match(role, role, _text_of(messages) if not text else text, _text_of(messages))
        if fmt == "json" and not isinstance(out, str):
            out = json.dumps(out)
        if isinstance(out, dict) and ("content" in out or "tool_calls" in out):
            return models.ChatResult(model="scripted", content=out.get("content", ""),
                                     tool_calls=list(out.get("tool_calls") or []), served_by="scripted")
        return models.ChatResult(model="scripted", content=str(out), served_by="scripted")

    async def stream_chat(self, role: str, messages: list[dict], *, tools: list[dict] | None = None,
                          think: Any = False, options: dict | None = None,
                          timeout: float = 300.0) -> AsyncIterator[dict]:
        res = await self.chat(role, messages, tools=tools, think=think, options=options, timeout=timeout)
        for piece in re.findall(r"\S+\s*", res.content):
            yield {"type": "content", "text": piece}
        for tc in res.tool_calls:
            yield {"type": "tool_call", **tc}
        yield {"type": "done", "result": res}


# --------------------------------------------------------------------------------- Cassette

_ISO = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?")
_CLOCK = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b")
_EPOCH = re.compile(r"\b1[5-9]\d{8}(?:\.\d+)?\b")
_WEEKDAY = re.compile(r"\b(?:Mon|Tues?|Wednes|Thurs?|Fri|Satur|Sun)day\b")


def mask_timestamps(text: str) -> str:
    text = _ISO.sub("<ts>", text)
    text = _EPOCH.sub("<epoch>", text)
    text = _CLOCK.sub("<time>", text)
    return _WEEKDAY.sub("<day>", text)


def normalize_messages(messages: list[dict]) -> str:
    norm = [{"role": m.get("role"), "content": mask_timestamps(str(m.get("content") or "")),
             "tool_calls": m.get("tool_calls") or None} for m in messages]
    return json.dumps(norm, sort_keys=True, ensure_ascii=False, default=str)


def cassette_key(role: str, messages: list[dict], fmt: Any = None) -> str:
    payload = f"{role}\n{fmt or ''}\n{normalize_messages(messages)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _result_to_dict(res: models.ChatResult) -> dict:
    return {"model": res.model, "content": res.content, "thinking": res.thinking,
            "tool_calls": res.tool_calls, "done_reason": res.done_reason}


class Cassette:
    """``mode="replay"``: look up recordings, raise ``CassetteMiss`` otherwise.
    ``mode="record"``: call ``inner`` (any backend), save each result, return it."""

    def __init__(self, path: "str | Path", mode: str = "replay", inner: Any = None) -> None:
        if mode not in ("replay", "record"):
            raise ValueError("mode must be replay or record")
        if mode == "record" and inner is None:
            raise ValueError("record mode needs an inner backend")
        self.path, self.mode, self.inner = Path(path), mode, inner
        self.entries: dict[str, dict] = {}
        if self.path.exists():
            try:
                self.entries = json.loads(self.path.read_text(encoding="utf-8")).get("entries", {})
            except (OSError, ValueError) as e:
                raise ValueError(f"unreadable cassette {self.path}: {e}") from e
        self.hits = self.misses = 0

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"version": 1, "entries": self.entries}, indent=1, sort_keys=True),
                             encoding="utf-8")

    async def chat(self, role: str, messages: list[dict], **kw: Any) -> models.ChatResult:
        key = cassette_key(role, messages, kw.get("fmt"))
        if self.mode == "record":
            res = await self.inner.chat(role, messages, **kw)
            self.entries[key] = {"role": role, "result": _result_to_dict(res)}
            self.save()
            return res
        entry = self.entries.get(key)
        if entry is None:
            self.misses += 1
            raise CassetteMiss(f"no recording for role={role} key={key[:12]} "
                               f"(normalized: {normalize_messages(messages)[:160]})")
        self.hits += 1
        r = entry["result"]
        return models.ChatResult(model=r["model"], content=r["content"], thinking=r.get("thinking", ""),
                                 tool_calls=r.get("tool_calls") or [], done_reason=r.get("done_reason"),
                                 served_by="cassette")

    async def stream_chat(self, role: str, messages: list[dict], **kw: Any) -> AsyncIterator[dict]:
        kw = {k: v for k, v in kw.items() if k in ("tools", "think", "options", "timeout")}
        res = await self.chat(role, messages, **kw)
        for piece in re.findall(r"\S+\s*", res.content):
            yield {"type": "content", "text": piece}
        yield {"type": "done", "result": res}
