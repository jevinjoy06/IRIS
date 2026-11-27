"""Forge sandbox, CHILD side (chunk F2-a, hardened by the SA-F2 fixes). Runs inside the sandboxed interpreter, after the
OS limits are applied and the audit hook is armed, and before any forged code has been read.

Lifecycle (driven by ``hub.sandbox.boot`` with ``--forge``):
  1. ``Session(cfg)`` (before the hook exists): preload every allowlisted module, the codecs and ``_strptime`` so no
     import is needed later, bind the raw pipe primitives, then NEUTRALISE the import machinery (see below).
  2. ``Session.serve()``: read the 32-byte frame key, then ONE ``init`` frame (the forged source + arguments) from
     the parent, compile it (the single ``compile`` the hook allows), exec it with a private ``__builtins__`` and
     call ``run(args, iris)``.

Wire protocol (both directions): 4-byte big-endian length, then a 64-character hex HMAC-SHA256 tag, then a UTF-8 JSON
object of at most ``MAX_FRAME_BYTES``. The tag covers ``direction byte + 8-byte sequence number + body`` and is keyed with a
random 32-byte secret the parent writes as the very first bytes of the child's stdin (never in argv/env: the
``"n"`` nonce in every body stays only as a public run id; it is in ``sys.orig_argv``). A frame with a bad tag, a
replayed or skipped sequence number, a wrong nonce or a bad shape ends the run as ``protocol``. The one exception
is a ``violation``/``fatal`` frame with an all-"0" tag, which the dying child emits without needing the key; the
parent accepts it as exactly that (it can only turn the run into a failure).

What forged code can reach: ``iris.call(tool, args)`` (a request to the parent's broker), ``iris.log(text)``,
``iris.now()`` (fixed per run) and ``iris.random()`` (seeded). Its stdout/stderr are in-memory capped sinks.

What HOLDS (verified by tests/test_forge_sandbox.py, SA-F2 fixes 1 and 2):
  * The channel object (key, sequence counters, raw descriptors) lives only in the local variables of a generator
    (``_bridge_server``) that nobody but the harness drives. ``iris.call``/``iris.log`` are functions rebuilt with a
    private empty ``__builtins__`` and a one-cell closure holding ``generator.send``: ``__closure__``,
    ``__globals__``, ``__wrapped__``, ``__defaults__`` and ``__reduce__`` lead to that bound method and a generator
    object only; reading a generator's frame (``gi_frame``/``gi_code``/``gi_yieldfrom``), a traceback's frame, ``sys._getframe``
    and every ``gc.*`` function are refused by the audit hook. The ``Session``/``ForgeControl`` objects are
    not reachable from anything forged code can hold (the import guard and meta-path finder close over a generator
    ``send``, not over the session).
  * The import machinery cannot be used to obtain modules the import statement would refuse: the loader/finder
    classes in ``_frozen_importlib`` / ``_frozen_importlib_external`` (``BuiltinImporter``, ``FrozenImporter``,
    ``ExtensionFileLoader``, ``SourceFileLoader`` ...) have ``load_module``, ``create_module``, ``exec_module``,
    ``get_code``, ``get_data``, ``get_source`` and ``source_to_code`` replaced by stubs that kill the run with an audit
    violation; the dangerous globals (``_imp``, ``_os``, ``_io``, ``_thread``, ``_warnings``, ``marshal``,
    ``winreg`` ...) are removed from those two modules' dictionaries so ``_load_unlocked`` / ``_imp.create_builtin``
    cannot be reached through any function of the machinery; ``nt/posix/_winapi/_thread/_signal/msvcrt/winreg/
    marshal/gc/atexit/_imp/_frozen_importlib*/importlib*/zipimport`` are removed from ``sys.modules``; the hook
    refuses any ``import`` event naming a loader module and any ``_imp.*`` event.
  * Forging a protocol frame requires the key, which forged code cannot read. Writing raw bytes to fd 0/1 can only
    desynchronise the stream, which the parent treats as ``protocol`` (child killed).

What does NOT hold (honest list):
  * CPython fires no audit event for ``os.read/write/dup/close/fstat/lseek`` (checked on 3.13), so the hook cannot
    deny them from non-harness call sites. A forged tool that reaches the real ``os`` module through the object
    graph (``os._wrap_close.__init__.__globals__``, or any builtin function's ``__self__``, which is its module,
    e.g. ``os.write.__self__`` is ``nt``) can read/write/close the two pipe descriptors; the effect is limited to
    killing or desynchronising its own run, to reading the parent's replies (it already receives those) and to
    writing stderr noise. Live ``nt``/``_thread``/``sys`` objects are therefore still obtainable by that graph
    walk; every dangerous C entry point on them fires its own audit event and is denied.
  * ``object.__subclasses__()``, ``__globals__``, ``__closure__`` and ``__self__`` fire no event; the stdlib's own
    classes expose their modules' globals. This is inherent to an in-process audit-hook sandbox (UD-F2).
  * A forged call ``__import__('_strptime', {}, {}, [])`` is accepted (same arguments ``datetime.strptime`` uses);
    it returns the already-loaded stdlib module, nothing new.
"""
from __future__ import annotations

import builtins
import hmac
import importlib
import io
import json
import os
import random
import struct
import sys
from types import FunctionType

from hub.forge import staticcheck
from hub.sandbox import audit

EXIT_VIOLATION = 98
EXIT_PROTOCOL = 99
MAX_FRAME_BYTES = 512 * 1024
MAX_TOOL_NAME = 128
KEY_BYTES = 32
MAC_CHARS = 64                      # hex HMAC-SHA256 tag, the first 64 bytes of every frame body
FORGED_NAME = audit.FORGE_FORGED_FILENAME
# builtins that stay although the static checker forbids naming them (class statements need them)
_KEEP_BUILTINS = frozenset({"__build_class__", "super", "classmethod", "staticmethod", "property"})
# preloaded for the tests that look underneath the import guard (debug seam only)
DEBUG_PRELOAD = ("os", "io", "pathlib", "socket", "subprocess", "ctypes", "shutil", "pickle", "marshal", "threading",
                 "signal", "mmap", "importlib", "sys", "builtins", "gc", "inspect", "tempfile", "glob", "types",
                 "importlib.util", "_thread", "traceback", "sqlite3", "urllib.request", "posixpath", "ntpath")


_UNLOAD = ("os", "subprocess", "socket", "_socket", "ctypes", "_ctypes", "threading", "signal", "pathlib", "shutil",
           "tempfile", "importlib", "importlib.util", "importlib.machinery", "importlib.abc", "inspect", "glob",
           "sqlite3", "urllib", "urllib.request", "pickle", "mmap", "gc", "traceback", "multiprocessing", "asyncio",
           "selectors", "select", "ssl", "http", "winreg", "msvcrt", "_winapi", "resource", "fcntl")
# Import machinery and native modules removed from sys.modules (always, even when a debug module list is preloaded
# for them, EXCEPT the names the debug seam explicitly asked for).
_UNLOAD_LOADERS = ("_frozen_importlib", "_frozen_importlib_external", "_imp", "importlib._bootstrap",
                   "importlib._bootstrap_external", "zipimport", "nt", "posix", "_winapi", "_thread", "_signal",
                   "msvcrt", "winreg", "_winreg", "marshal", "gc", "atexit", "_posixsubprocess")
_LOADER_MODULES = ("_frozen_importlib", "_frozen_importlib_external", "zipimport")
# Methods that turn a name/spec into a live module or code object. Replaced on every class of the loader modules.
_DENY_METHODS = ("load_module", "create_module", "exec_module", "get_code", "get_data", "get_source",
                 "source_to_code", "find_module", "load_module_shim")
# Names removed from the dictionaries of the two loader modules (every function of the machinery shares them).
_PRUNE_GLOBALS = ("_imp", "_os", "_io", "_thread", "_warnings", "marshal", "winreg", "_winreg", "_bootstrap",
                  "_bootstrap_external", "nt", "posix")


class _FrameError(Exception):
    pass


def _make_die(nonce: str, wfd: int):
    """The dying path: needs no key, writes an unauthenticated (zero tag) violation/fatal frame and exits."""
    write, exit_ = os.write, os._exit
    pack, dumps = struct.pack, json.dumps

    def die(code: int, reason: str) -> None:
        try:
            body = dumps({"k": "violation" if code == EXIT_VIOLATION else "fatal", "why": str(reason)[:200], "n": nonce},
                         ensure_ascii=True, separators=(",", ":")).encode("ascii")
            body = b"0" * MAC_CHARS + body
            view = memoryview(pack(">I", len(body)) + body)
            while len(view):
                view = view[write(wfd, view):]
        except BaseException:  # noqa: BLE001 - dying anyway; the exit code alone is the signal
            pass
        exit_(code)
    return die


class _Chan:
    """Framed, authenticated JSON over two raw descriptors. Created in ``Session.serve`` and handed to the bridge
    generator only: no attribute of any object forged code can reach refers to it."""

    def __init__(self, nonce: str, rfd: int, wfd: int, die) -> None:
        self._n = nonce
        self._rfd, self._wfd = rfd, wfd
        self._read, self._write = os.read, os.write
        self._die = die
        self._key = b""
        self._sseq = self._rseq = 0

    def _exact(self, n: int) -> bytes:
        parts, left = [], n
        while left:
            chunk = self._read(self._rfd, min(left, 65536))
            if not chunk:
                self._die(EXIT_PROTOCOL, "parent closed the pipe")
            parts.append(chunk)
            left -= len(chunk)
        return b"".join(parts)

    def read_key(self) -> None:
        self._key = self._exact(KEY_BYTES)

    def _mac(self, direction: bytes, seq: int, body: bytes) -> bytes:
        return hmac.new(self._key, direction + seq.to_bytes(8, "big") + body, "sha256").hexdigest().encode("ascii")

    def send(self, obj: dict) -> None:
        obj["n"] = self._n
        body = json.dumps(obj, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("ascii")
        if len(body) > MAX_FRAME_BYTES:
            raise _FrameError("frame too large")
        body = self._mac(b"C", self._sseq, body) + body
        if len(body) > MAX_FRAME_BYTES + MAC_CHARS:
            raise _FrameError("frame too large")
        view = memoryview(struct.pack(">I", len(body)) + body)
        self._sseq += 1
        while len(view):
            view = view[self._write(self._wfd, view):]

    def recv(self) -> dict:
        (n,) = struct.unpack(">I", self._exact(4))
        if n > MAX_FRAME_BYTES + MAC_CHARS or n < MAC_CHARS:
            self._die(EXIT_PROTOCOL, "oversize or short frame from parent")
        raw = self._exact(n)
        tag, body = raw[:MAC_CHARS], raw[MAC_CHARS:]
        if not hmac.compare_digest(tag, self._mac(b"P", self._rseq, body)):
            self._die(EXIT_PROTOCOL, "frame from the parent failed authentication (bad tag or sequence)")
        self._rseq += 1
        try:
            msg = json.loads(body)
        except (ValueError, RecursionError, UnicodeDecodeError):
            self._die(EXIT_PROTOCOL, "malformed frame from parent")
        if not isinstance(msg, dict) or msg.get("n") != self._n:
            self._die(EXIT_PROTOCOL, "bad nonce or shape from parent")
        return msg


class _Sink(io.TextIOBase):
    """In-memory capped stand-in for stdout / stderr: forged output is data, never a channel."""

    def __init__(self, cap: int) -> None:
        super().__init__()
        self._cap, self._n, self._parts = cap, 0, []
        self.truncated = False

    def writable(self) -> bool:
        return True

    def write(self, s) -> int:
        if not isinstance(s, str):
            raise TypeError("write() argument must be str")
        room = self._cap - self._n
        if room > 0:
            chunk = s[:room]
            self._parts.append(chunk)
            self._n += len(chunk)
        if len(s) > max(room, 0):
            self.truncated = True
        return len(s)

    def text(self) -> str:
        return "".join(self._parts)


# ---------------------------------------------------------------------------------------------------------------------
# Opaque callables. Everything the forged side can hold is rebuilt with a private globals dict (empty __builtins__ plus
# the one or two exception classes it raises) and closure cells that contain only a bound ``generator.send``.
# ---------------------------------------------------------------------------------------------------------------------
def _rebuild(fn, builtins_dict: dict):
    """Copy ``fn`` (a closure created below) so its ``__globals__`` is a throwaway dict, not this module."""
    return FunctionType(fn.__code__, {"__builtins__": builtins_dict}, fn.__name__, fn.__defaults__, fn.__closure__)


def _killer(die):
    reason = yield
    while True:
        die(EXIT_VIOLATION, reason)
        reason = yield


def _make_kill(die):
    gen = _killer(die)
    next(gen)
    return gen.send


def _make_deny(kill, label: str):
    def deny(*a, **k):
        kill(label)
    return _rebuild(deny, {})


def _bridge_server(chan: _Chan, log_cap: int, token):
    """Owns the channel. Driven only through ``send(request)``; answers with ``(status, value)``. Requests whose first
    element is ``token`` (an object only the harness holds) are the harness's private operations; everything else is
    what the forged side may ask for: ``("call", tool, args)``, ``("log", text)``, ``("now",)``, ``("rand",)``."""
    next_id = 0
    log_bytes = 0
    now_text = ""
    rng = random.Random(0)
    reply = (1, "iris: not ready")
    while True:
        try:
            req = yield reply
            reply = (1, "iris: bad request")
            if type(req) is not tuple or not req:
                continue
            if req[0] is token:
                op = req[1]
                if op == "key":
                    chan.read_key()
                    reply = (0, None)
                elif op == "recv":
                    reply = (0, chan.recv())
                elif op == "setup":
                    now_text, rng = str(req[2]), random.Random(req[3])
                    reply = (0, None)
                elif op == "final":
                    try:
                        chan.send(req[2])
                        reply = (0, None)
                    except _FrameError:
                        reply = (1, "frame too large")
                continue
            kind = req[0]
            if kind == "now" and len(req) == 1:
                reply = (0, now_text)
            elif kind == "rand" and len(req) == 1:
                reply = (0, rng.random())
            elif kind == "log" and len(req) == 2:
                t = str(req[1])[:512]
                if log_bytes + len(t) > log_cap:
                    reply = (0, None)
                    continue
                log_bytes += len(t)
                chan.send({"k": "log", "t": t})
                reply = (0, None)
            elif kind == "call" and len(req) == 3:
                tool, args = req[1], req[2]
                if not isinstance(tool, str) or not tool or len(tool) > MAX_TOOL_NAME:
                    reply = (1, "iris.call: tool must be a short non-empty string")
                    continue
                if args is None:
                    args = {}
                if not isinstance(args, dict):
                    reply = (2, "iris.call: args must be a dict")
                    continue
                next_id += 1
                rid = next_id
                try:
                    chan.send({"k": "call", "id": rid, "tool": tool, "args": args})
                except (_FrameError, TypeError, ValueError, RecursionError):
                    reply = (1, "iris.call: arguments are too large or not JSON")
                    continue
                msg = chan.recv()
                if msg.get("k") != "result" or msg.get("id") != rid or not isinstance(msg.get("v"), dict):
                    chan._die(EXIT_PROTOCOL, "unexpected reply to a bridge call")
                reply = (0, msg["v"])
        except GeneratorExit:
            raise
        except BaseException:  # noqa: BLE001 - a hostile throw()/odd request must not kill the server
            reply = (1, "iris: request failed")


def _make_surface(send):
    """The ``iris`` object forged code receives (built before the hook exists: FunctionType is refused afterwards)."""
    def call(tool, args=None):
        status, value = send(("call", tool, args))
        if status == 0:
            return value
        raise (TypeError if status == 2 else ValueError)(value)

    def log(text):
        send(("log", text))
        return None

    def now():
        return send(("now",))[1]

    def rand():
        return send(("rand",))[1]

    exc = {"TypeError": TypeError, "ValueError": ValueError}
    Iris = type("Iris", (), {"__slots__": (), "call": staticmethod(_rebuild(call, exc)),
                             "log": staticmethod(_rebuild(log, {})), "now": staticmethod(_rebuild(now, {})),
                             "random": staticmethod(_rebuild(rand, {}))})
    return Iris()


def _neutralise_importers(kill) -> None:
    """SA-F2 finding 1. Runs before the audit hook exists and before forged code is read."""
    mods = [sys.modules.get(n) for n in _LOADER_MODULES]
    mods = [m for m in mods if m is not None]
    stubs = {}
    for m in mods:
        for obj in list(vars(m).values()):
            if isinstance(obj, type) and getattr(obj, "__module__", "") in _LOADER_MODULES:
                for meth in _DENY_METHODS:
                    if meth in obj.__dict__:
                        stub = stubs.get(meth) or stubs.setdefault(meth, _make_deny(kill, f"import machinery: {meth}"))
                        try:
                            setattr(obj, meth, stub)
                        except (TypeError, AttributeError):
                            pass
    # any use of a removed global (``_imp.create_builtin``, ``_os.write``, ``_bootstrap._load_unlocked`` ...) kills the run
    denier = type("_Gone", (), {"__slots__": (), "__getattr__": _make_deny(kill, "import machinery: internal module")})()
    for m in mods:
        d = vars(m)
        for name in _PRUNE_GLOBALS:
            if name in d:
                d[name] = denier
    # a module's __loader__ / __spec__ are the other way to a loader: strip them from every loaded module
    for name, mod in list(sys.modules.items()):
        if name in ("builtins", "sys"):
            continue
        for attr in ("__loader__", "__spec__"):
            try:
                if getattr(mod, attr, None) is not None:
                    setattr(mod, attr, None)
            except (AttributeError, TypeError):
                pass


class Session:
    def __init__(self, cfg: dict) -> None:
        self._cfg = dict(cfg)
        self._die = _make_die(cfg["nonce"], cfg.get("wfd", 1))
        self._kill = _make_kill(self._die)
        self._ctl = None
        self._token = object()
        server = _bridge_server(_Chan(cfg["nonce"], cfg.get("rfd", 0), cfg.get("wfd", 1), self._die),
                                int(cfg["log_cap"]), self._token)
        next(server)
        self._priv = server.send
        self._iris = _make_surface(server.send)
        dbg = [m for m in cfg.get("debug_imports", ()) if m]
        self._off = frozenset(m for m in cfg.get("debug_off", ()) if m)
        self.all_imports = "*" in dbg
        names = set(staticcheck.ALLOWED_IMPORTS) | set(staticcheck.ALLOWED_SUBMODULES)
        for mod in sorted(names | set(audit.FORGE_INTERNAL_IMPORTS)):
            try:
                importlib.import_module(mod)
            except ImportError:
                pass  # e.g. a codec this build lacks; refusing later is the safe outcome
        extra = DEBUG_PRELOAD if self.all_imports else tuple(m for m in dbg if m != "*")
        for mod in extra:
            try:
                importlib.import_module(mod)
            except ImportError:
                pass
        self.allowed = frozenset(names) | frozenset(m for m in dbg if m != "*")
        if not self.all_imports and "machinery" not in self._off:
            _neutralise_importers(self._kill)   # the debug "all imports" seam needs a working machinery
        if not self.all_imports:
            # Drop cached copies of dangerous modules from sys.modules so that a re-import (for example through a
            # real __import__ reached by another route) fires an `import` audit event the hook refuses, instead of
            # silently returning the cached module. Modules already referenced elsewhere stay alive (known gap).
            for mod in _UNLOAD:
                if mod not in self.allowed:
                    sys.modules.pop(mod, None)
            for mod in _UNLOAD_LOADERS:
                if mod not in self.allowed and "machinery" not in self._off:
                    sys.modules.pop(mod, None)

    # -- wiring (boot) ---------------------------------------------------------------------------------------------
    def violation(self, reason: str) -> None:
        self._die(EXIT_VIOLATION, reason)

    def bind(self, ctl: "audit.ForgeControl") -> None:
        self._ctl = ctl

    # -- the import guard --------------------------------------------------------------------------------------------
    def _install_import_guard(self):
        allowed = self.allowed                       # explicit imports by forged code: the forge allowlist only
        lazy = self.allowed | audit.FORGE_INTERNAL_IMPORTS   # the interpreter's own lazy imports (codecs, strptime)
        allow_all = self.all_imports
        guard_off = "guard" in self._off
        finder_off = "finder" in self._off
        real_import = builtins.__import__
        kill = self._kill

        def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
            if not allow_all and not guard_off and not _strptime_call(name, fromlist, level):
                if level != 0 or not isinstance(name, str) or name not in allowed:
                    kill(f"import of {str(name)[:60]!r} is not on the allowlist")
            return real_import(name, globals, locals, fromlist, level)

        class _Finder:
            """First on sys.meta_path: refuses every module that is not allowlisted (same list as the static check)."""

            @staticmethod
            def find_spec(name, path=None, target=None):
                if not allow_all and name not in lazy:
                    kill(f"import of {name[:60]!r} is not on the allowlist")
                return None

        if not finder_off:
            sys.meta_path.insert(0, _Finder)
        return guarded_import

    # -- forged-code environment --------------------------------------------------------------------------------------
    def _safe_builtins(self, guarded_import) -> dict:
        removed = (set(staticcheck.FORBIDDEN_BUILTINS) - _KEEP_BUILTINS) | {"open", "__import__"}
        if self.all_imports:
            removed.discard("open")    # debug seam only: lets the tests reach the audit hook's `open` rule
        d = {k: v for k, v in vars(builtins).items() if k not in removed}
        d["__import__"] = guarded_import
        return d

    # -- the run -----------------------------------------------------------------------------------------------------
    def serve(self) -> None:
        cfg = self._cfg
        die = self._die
        priv, token = self._priv, self._token
        out, err = _Sink(cfg["stdio_cap"]), _Sink(cfg["stdio_cap"])

        def finish(frame: dict) -> None:
            frame.update(out=out.text(), err=err.text(), trunc=out.truncated or err.truncated)
            if priv((token, "final", frame))[0] != 0:
                die(EXIT_PROTOCOL, "result frame too large")
            os._exit(0)

        def fail(kind: str, e: BaseException) -> None:
            try:
                msg = str(e)[:300]
            except BaseException:  # noqa: BLE001 - a hostile __str__ must not break reporting
                msg = "(unprintable)"
            finish({"k": "error", "type": kind, "name": type(e).__name__, "msg": msg})

        try:
            priv((token, "key"))
            status, init = priv((token, "recv"))
            if status != 0:
                die(EXIT_PROTOCOL, "no init frame")
            if init.get("k") != "init" or not isinstance(init.get("code"), str) or not isinstance(init.get("args"), dict):
                die(EXIT_PROTOCOL, "bad init frame")
            guarded = self._install_import_guard()
            sys.stdout, sys.stderr, sys.stdin = out, err, None
            sys.argv = ["forged"]
            ctl = self._ctl
            ctl.allow_compile(True)
            try:
                code_obj = compile(init["code"], FORGED_NAME, "exec", dont_inherit=True)
            except (SyntaxError, ValueError, RecursionError, MemoryError) as e:
                fail("syntax", e)
                return
            finally:
                ctl.allow_compile(False)
            priv((token, "setup", init.get("now", ""), init.get("seed", 0)))
            iris = self._iris
            g = {"__builtins__": self._safe_builtins(guarded), "__name__": "forged_tool", "__doc__": None}
            ctl.expect_exec(code_obj)
            try:
                exec(code_obj, g)  # noqa: S102 - the one sanctioned exec (hook: identity of the code object)
                entry = g.get("run")
                if not callable(entry):
                    raise TypeError("the tool does not define run(args, iris)")
                value = entry(init["args"], iris)
                text = json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
            except (TypeError, ValueError) as e:
                fail("error", e)
                return
            except BaseException as e:  # noqa: BLE001 - includes RecursionError, MemoryError, SystemExit from forged code
                fail("error", e)
                return
            if len(text) > cfg["out_cap"]:
                finish({"k": "error", "type": "oversize", "name": "Oversize",
                        "msg": f"result is {len(text)} bytes; the limit is {cfg['out_cap']}"})
                return
            finish({"k": "done", "r": text})
        except BaseException as e:  # noqa: BLE001 - harness bug or hostile state: die loudly, never hang
            die(EXIT_PROTOCOL, f"harness failure: {type(e).__name__}: {str(e)[:100]}")


def _strptime_call(name, fromlist, level) -> bool:
    """``datetime.strptime`` (C code) imports ``_strptime`` through the forged frame's ``__import__`` with an EMPTY LIST
    fromlist. A direct ``import _strptime`` statement passes ``None``, ``from _strptime import x`` a non-empty tuple and
    a plain ``__import__('_strptime')`` the default ``()``: all of those stay refused."""
    return name == "_strptime" and level == 0 and type(fromlist) is list and not fromlist
