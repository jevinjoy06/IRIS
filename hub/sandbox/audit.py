"""PEP 578 audit-hook policy for sandboxed Python (defence in depth, NOT an OS sandbox).

Residual escapes this does not stop: native code reached through an already-loaded extension, C-level file
APIs that fire no audit event, and arbitrary syscalls once any ctypes handle exists. The real boundary
should be an OS one: run the interpreter in an AppContainer / low-integrity process with no network
capability (follow-up; launcher work, no admin needed for AppContainer profiles). Until then the Job Object
limits plus the scrubbed environment are the hard parts.

:func:`make_hook` builds the hook (testable without installing it: hooks cannot be removed);
:func:`install` installs one in the current process. The hook raises ``PermissionError`` for
network access (unless ``network=True``), process creation, ``ctypes`` library loading,
registry access, writes outside the allowed directories, reads of protected secret paths, the
modules in ``BLOCKED_MODULES``, any touch of the hub database (or the state files beside it) and any write to what the hub
keeps or runs (``read_only``: its data folder, code, keys and settings), even inside an allowed folder. :func:`install` also stops
SQLite attaching further databases (``ATTACH``, ``VACUUM``).

This is not a security boundary: code written to get around the hook can, and a way that is known
is still open. Do not run code you do not trust here and rely on the hook to contain it.
"""
from __future__ import annotations

import os
import stat
import sys
from collections.abc import Callable, Iterable
from pathlib import Path

BLOCKED_ALWAYS = frozenset({
    "subprocess.Popen", "os.system", "os.exec", "os.spawn", "os.posix_spawn", "os.startfile",
    "ctypes.dlopen", "ctypes.dlsym", "ctypes.call_function",
    "_winapi.CreateProcess", "winreg.OpenKey", "winreg.CreateKey", "winreg.ConnectRegistry",
    "winreg.OpenKeyEx", "winreg.SetValue", "winreg.DeleteKey", "winreg.DeleteValue",
    "msvcrt.locking", "msvcrt.open_osfhandle",
    # raw handle / link / pipe creation sidesteps the `open` event
    "_winapi.CreateFile", "_winapi.CreateJunction", "_winapi.CreateNamedPipe",
    # touching other processes
    "os.kill", "os.killpg", "os.fork", "os.forkpty",
    "_winapi.OpenProcess", "_winapi.TerminateProcess", "_winapi.DuplicateHandle",
    # a loaded sqlite extension is native code
    "sqlite3.enable_load_extension", "sqlite3.load_extension",
})
# Modules that run code this hook does not see (Tcl has its own ``exec`` and file commands; a sub-interpreter starts
# without our hook; the CPython test modules can do the same). Matched on the LAST component of an imported name, which
# is what picks an extension's init function, so a renamed load is refused too.
BLOCKED_MODULES = frozenset({
    "_tkinter", "_interpreters", "_xxsubinterpreters", "_testcapi", "_testinternalcapi", "_testlimitedcapi",
    "_testmultiphase", "_testsinglephase",
})
_SQLITE_LIMIT_ATTACHED = 7
_SQLITE_SIDE_FILES = ("", "-wal", "-shm", "-journal")
_BESIDE_DB = ("kill_state.json", *("fg_journal.db" + s for s in _SQLITE_SIDE_FILES))  # hub/kill.py, hub/agent/journal.py
BLOCKED_NETWORK = frozenset({
    "socket.connect", "socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr",
    "socket.bind", "socket.sendto", "socket.sendmsg", "socket.getnameinfo", "socket.__new__",
})
# introspection that would let sandboxed code find the hook / policy objects and edit them in place
BLOCKED_INTROSPECTION = frozenset({
    "gc.get_objects", "gc.get_referrers", "gc.get_referents", "sys._getframe", "sys._current_frames",
    "sys._current_exceptions", "sys.settrace", "sys.setprofile",
})
_FUNC_INTERNALS = frozenset({"__code__", "__globals__", "__closure__", "__defaults__", "__kwdefaults__",
                             "__builtins__", "cell_contents"})
# events whose leading arguments are filesystem names that must never be UNC / WebDAV / device paths
_NAME_EVENTS = frozenset({"open", "os.listdir", "os.scandir", "os.chdir", "os.mkdir", "os.rmdir", "os.remove",
                          "os.rename", "os.chmod", "os.truncate", "os.utime", "os.symlink", "os.link",
                          "os.walk", "os.stat", "os.lstat", "os.readlink", "shutil.copyfile", "shutil.move",
                          "shutil.rmtree", "shutil.copytree", "glob.glob", "os.mkfifo", "sqlite3.connect",
                          "_winapi.CopyFile2"})
_BS = chr(92)
_WRITE_FLAGS = (os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC
                | getattr(os, "O_TEMPORARY", 0))  # Windows: the file is deleted when it is closed
# path events: (event name -> indexes of path arguments that are WRITTEN/changed)
_PATH_WRITE_EVENTS = {
    "os.remove": (0,), "os.rmdir": (0,), "os.mkdir": (0,), "os.rename": (0, 1), "os.chmod": (0,),
    "os.truncate": (0,), "os.symlink": (0, 1), "os.link": (0, 1), "shutil.copyfile": (1,),
    "shutil.move": (1,), "shutil.rmtree": (0,), "os.utime": (0,),
}


def _is_network_path(p) -> bool:
    """True for UNC / WebDAV / device-namespace names (two leading separators followed by a host, host@port,
    a dot or a question mark; or the NT prefix with two question marks). Resolving one touches the network
    (even a plain realpath does), so it is refused on the raw string BEFORE any lookup. Only the drive-letter
    extended form (two separators, ?, separator, drive letter, colon) is allowed."""
    if isinstance(p, os.PathLike):
        try:
            p = os.fspath(p)
        except TypeError:
            return False
    if isinstance(p, bytes):
        try:
            p = os.fsdecode(p)
        except (UnicodeDecodeError, ValueError):
            return True
    if not isinstance(p, str):
        return False
    q = p.replace("/", _BS)
    if q.startswith(_BS * 2):
        rest = q[2:]
        return not (len(rest) >= 4 and rest[0] == "?" and rest[1] == _BS and rest[2].isalpha() and rest[3] == ":")
    return q.startswith(_BS + "??" + _BS)


def _norm(p) -> Path | None:
    if isinstance(p, bytes):
        try:
            p = os.fsdecode(p)
        except (UnicodeDecodeError, ValueError):
            return None
    if isinstance(p, int) or p is None:
        return None
    try:
        return Path(os.path.realpath(os.fspath(p)))  # follow symlinks / junctions
    except (TypeError, ValueError, OSError):
        return None


def _inside(path: Path, roots: Iterable[Path]) -> bool:
    low = [str(x).lower() for x in path.parents] + [str(path).lower()]
    return any(str(r).lower() in low for r in roots)


def _refuse_hardlinked(p: Path) -> None:
    """A write through a hard link edits the other name too (possibly outside the sandbox)."""
    try:
        st = os.stat(p)
    except OSError:
        return  # does not exist yet: a new file has one link
    # Only regular files: on POSIX a directory's link count is 2 + its subdirectories (and tempfile opens the
    # scratch directory itself with O_TMPFILE), which says nothing about a second name for a file's data.
    if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
        raise PermissionError(f"sandbox: {p.name} has more than one hard link; writing is not allowed")


def _is_forge_data(p: Path) -> bool:
    """Tool Forge data files (SA-F4 F-3): never opened for writing, even inside an explicitly allowed folder."""
    low = [x.lower() for x in p.parts]
    n = low[-1] if low else ""
    return (n.startswith(("forge.db", "forge_trusted_hubs", "forge_seal", "forge-seal", "forge_signing", "forge-signing"))
            or any(x.startswith(("iris_forge_", "forge_scratch")) for x in low))


def _is_write(mode, flags) -> bool:
    if isinstance(mode, str) and any(c in mode for c in "wax+"):
        return True
    return isinstance(flags, int) and bool(flags & _WRITE_FLAGS)


def _spellings(path: Path | str) -> set[str]:
    """Every name a kept path goes by: as configured, with its links (symlinks, junctions) followed one step at a time,
    and fully resolved. Whoever can move a folder holding any of these can put other files at the configured path."""
    todo = [os.path.abspath(str(path))]
    found = {os.path.realpath(str(path)), *todo}
    while todo and len(found) < 64:  # a loop of links must end
        head, tail = todo.pop(), []
        while os.path.dirname(head) != head:
            try:
                target = os.readlink(head).removeprefix(_BS * 2 + "?" + _BS)
            except (OSError, ValueError):
                pass  # not a link
            else:
                step = os.path.normpath(os.path.join(os.path.dirname(head), target, *tail))
                if step not in found:
                    found.add(step)
                    todo.append(step)
            tail.insert(0, os.path.basename(head))
            head = os.path.dirname(head)
    return found


def hub_data_predicate(db_path: Path | str) -> Callable[[Path], bool]:
    """True for the hub's database (any ``iris.db*``, the configured path and its side files), the state files kept
    beside it, and a folder that holds the configured database (renaming or removing it takes the database along)."""
    names = [Path(s) for s in _spellings(db_path)]
    files = frozenset([(str(db) + suffix).lower() for db in names for suffix in _SQLITE_SIDE_FILES]
                      + [str(db.parent / name).lower() for db in names for name in _BESIDE_DB])
    holders = frozenset(str(x).lower() for db in names for x in db.parents)

    def check(p: Path) -> bool:
        text = str(p).lower()
        return p.name.lower().startswith("iris.db") or text in files or text in holders
    return check


def read_only_predicate(kept: Iterable[Path | str]) -> Callable[[Path], bool]:
    """True for each kept path, anything under it, and any folder that holds it (renaming or removing that takes it
    along). Every spelling of each ``kept`` path is taken now; the hook passes paths it has already resolved."""
    def plain(p) -> str:
        text = os.path.normcase(str(p)).lower()  # normcase folds nothing on macOS, whose disks ignore case
        long_form = _BS * 2 + "?" + _BS
        return (text[len(long_form):] if text.startswith(long_form) else text).rstrip(os.sep) + os.sep

    roots = tuple({plain(s) for k in kept for s in _spellings(k)})

    def check(p: Path) -> bool:
        text = plain(p)
        return any(text.startswith(r) or r.startswith(text) for r in roots)
    return check


def _refusal(message: str) -> Callable:
    """A function that only raises. Built in an empty namespace: its ``__globals__`` must not hand sandboxed code this
    module (the hook looks its helpers up there)."""
    scope: dict = {}
    exec("def refused(*args, **kwargs):\n    raise PermissionError(%r)" % message, {}, scope)  # noqa: S102
    return scope["refused"]


def close_side_doors() -> None:
    """Before the hook goes in: make the refused modules impossible to create. Built-in modules are made by
    ``_imp.create_builtin``, which raises no audit event, so every harmless one is imported now and the function is
    replaced; later imports of them come from ``sys.modules``."""
    import _imp
    for name in sys.builtin_module_names:
        if name not in BLOCKED_MODULES:
            try:
                __import__(name)
            except ImportError:
                pass
    _imp.create_builtin = _refusal("sandbox: creating a built-in module is not allowed")
    for name in [m for m in sys.modules if m.rsplit(".", 1)[-1] in BLOCKED_MODULES]:
        del sys.modules[name]


def lock_sqlite() -> object | None:
    """No ATTACH and no VACUUM INTO on any later connection: SQLite opens those files itself, with no audit event.
    SQLite calls our function for every new connection and it sets the attached-database limit to 0; the one Python
    method that could raise the limit again is removed from the type (a second copy of the type needs an import of
    ``_sqlite3``, which the hook then refuses). Returns an object the hook must keep alive, or None when the lock could
    not be proven to work (the hook then refuses every connection)."""
    try:
        import ctypes
        import gc

        import _sqlite3
        import sqlite3
        if sys.platform == "win32":
            library = ctypes.CDLL(os.path.join(os.path.dirname(_sqlite3.__file__), "sqlite3.dll"))
        else:
            library = ctypes.CDLL(getattr(_sqlite3, "__file__", None))
        limit = library.sqlite3_limit
        limit.argtypes, limit.restype = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int], ctypes.c_int
        signature = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)

        def on_open(db, _error, _api):
            limit(db, _SQLITE_LIMIT_ATTACHED, 0)
            return 0
        callback = signature(on_open)
        register = library.sqlite3_auto_extension
        register.argtypes, register.restype = [signature], ctypes.c_int
        if register(callback) != 0:
            return None
        ctypes.pythonapi.Py_IncRef(ctypes.py_object(callback))       # SQLite keeps the pointer: never free it
        table = gc.get_referents(sqlite3.Connection.__dict__)[0]
        table["setlimit"] = _refusal("sandbox: changing SQLite limits is not allowed")
        ctypes.pythonapi.PyType_Modified(ctypes.py_object(sqlite3.Connection))
        probe = sqlite3.connect(":memory:")
        try:
            if probe.getlimit(_SQLITE_LIMIT_ATTACHED) != 0 or sqlite3.Connection.setlimit is not table["setlimit"]:
                return None
        finally:
            probe.close()
        return callback
    except Exception:  # noqa: BLE001 - cannot lock it: no sqlite at all
        return None


def make_hook(write_dirs: Iterable[Path | str], is_protected: Callable[[Path], bool] | None = None,
              network: bool = False, hub_data: Callable[[Path], bool] | None = None, sqlite_ok: bool = True,
              sqlite_lock: object | None = None,
              read_only: Callable[[Path], bool] | None = None) -> Callable[[str, tuple], None]:
    roots = tuple(Path(os.path.realpath(str(d))) for d in write_dirs)
    # Policy state is bound here as closure constants: re-assigning the module globals (``audit.BLOCKED_ALWAYS =
    # frozenset()``) after install changes nothing. Closure cells themselves cannot be made read-only, and the
    # introspection events below refuse only some ways of reaching this function (see the module docstring).
    always = frozenset(BLOCKED_ALWAYS)
    net_events = frozenset(BLOCKED_NETWORK)
    introspection = frozenset(BLOCKED_INTROSPECTION)
    name_events = frozenset(_NAME_EVENTS)
    internals = frozenset(_FUNC_INTERNALS)
    allow_network = bool(network)
    # once the connection lock is in place, a fresh copy of ``_sqlite3`` would escape it
    modules = BLOCKED_MODULES | ({"_sqlite3"} if sqlite_lock is not None else frozenset())
    connections = bool(sqlite_ok)
    keep_alive = (sqlite_lock,)               # SQLite holds a pointer to it for the life of the process

    def hook(event: str, args: tuple) -> None:
        if event in always or event in introspection:
            raise PermissionError(f"sandbox: {event} is not allowed")
        if event == "import" and args:
            name = args[0]
            if isinstance(name, str) and name.rsplit(".", 1)[-1] in modules:
                raise PermissionError(f"sandbox: importing {name[:60]} is not allowed")
            return
        if event == "sqlite3.connect" and not (connections and keep_alive):
            raise PermissionError("sandbox: sqlite3 is not available (its connections could not be confined)")
        if event in net_events and not allow_network:
            raise PermissionError("sandbox: network access is off for this run")
        if event == "object.__setattr__" and len(args) > 1 and args[1] in internals:
            raise PermissionError("sandbox: changing function internals is not allowed")
        if event in name_events and args:
            for a in args[:2]:
                if _is_network_path(a):
                    raise PermissionError("sandbox: network (UNC / WebDAV) and device paths are not allowed")
        if event == "open" and args:
            p = _norm(args[0])
            if p is None:
                return
            mode = args[1] if len(args) > 1 else None
            flags = args[2] if len(args) > 2 else None
            if _is_write(mode, flags):
                if not _inside(p, roots):
                    raise PermissionError(f"sandbox: writing outside the scratch folder is not allowed ({p.name})")
                if (_is_forge_data(p) or (hub_data is not None and hub_data(p))
                        or (read_only is not None and read_only(p))):
                    raise PermissionError(f"sandbox: {p.name} is a protected file")
                _refuse_hardlinked(p)
            elif (is_protected is not None and is_protected(p)) or (hub_data is not None and hub_data(p)):
                raise PermissionError(f"sandbox: {p.name} is a protected file")
        elif event == "os.fchdir":
            raise PermissionError("sandbox: changing directory by file descriptor is not allowed")
        elif event == "os.chdir" and args:
            p = _norm(args[0])
            if p is None or not _inside(p, roots):
                raise PermissionError("sandbox: the working directory must stay in the scratch folder")
        elif event == "sqlite3.connect" and args:
            name = os.fsdecode(args[0]) if isinstance(args[0], (str, bytes, os.PathLike)) else None
            if name is None or name.strip().lower().startswith("file:"):
                raise PermissionError("sandbox: sqlite3 URI names are not allowed")
            if name not in (":memory:", ""):
                if ":" in name[2:] or (name[:2].count(":") and not os.path.isabs(name)):
                    raise PermissionError("sandbox: sqlite3 name is not a plain path")
                # SQLite resolves relative names against the process cwd, which can differ from what we
                # would assume: only absolute paths are accepted, then checked as given.
                if not os.path.isabs(name):
                    raise PermissionError("sandbox: sqlite3 needs an absolute path inside the scratch folder")
                full = name
                p = _norm(full)
                if (p is None or not _inside(p, roots) or (is_protected is not None and is_protected(p))
                        or (hub_data is not None and hub_data(p)) or (read_only is not None and read_only(p))):
                    raise PermissionError("sandbox: sqlite3 may only open databases in the scratch folder")
        elif event == "_winapi.CopyFile2" and len(args) > 1:
            # shutil.copy2 (3.12+, Windows) copies through this call with no ``open`` event: judge both ends here
            src, dst = _norm(args[0]), _norm(args[1])
            if dst is None or not _inside(dst, roots):
                raise PermissionError("sandbox: copying to a file outside the scratch folder is not allowed")
            if (_is_forge_data(dst) or (hub_data is not None and hub_data(dst))
                    or (read_only is not None and read_only(dst))):
                raise PermissionError(f"sandbox: {dst.name} is a protected file")
            _refuse_hardlinked(dst)
            if src is None or (is_protected is not None and is_protected(src)):
                raise PermissionError("sandbox: copying a protected file is not allowed")
        elif event in _PATH_WRITE_EVENTS:
            for i in _PATH_WRITE_EVENTS[event]:
                p = _norm(args[i]) if len(args) > i else None
                if p is not None and not _inside(p, roots):
                    raise PermissionError(f"sandbox: {event} outside the scratch folder is not allowed")
                if p is not None and ((hub_data is not None and hub_data(p))
                                      or (read_only is not None and read_only(p))):
                    raise PermissionError(f"sandbox: {p.name} is a protected file")

    return hook


def install(write_dirs: Iterable[Path | str], is_protected: Callable[[Path], bool] | None = None,
            network: bool = False, hub_data: Callable[[Path], bool] | None = None,
            read_only: Callable[[Path], bool] | None = None) -> None:
    lock = lock_sqlite()
    close_side_doors()
    sys.addaudithook(make_hook(write_dirs, is_protected, network, hub_data, sqlite_ok=lock is not None,
                               sqlite_lock=lock, read_only=read_only))


# ---------------------------------------------------------------------------------------------------------------------
# Tool Forge profile (chunk F2-a). Additive: nothing above this line changed, ``make_hook`` / ``install`` keep their
# exact run_python behaviour. The forge hook is STRICTER in three ways: (1) a violation does not raise (forged code
# could catch the exception and carry on) but calls ``on_violation`` which must end the process; (2) nothing outside
# the scratch directory may be opened, for reading either; (3) imports are an allowlist at the audit layer too.
# ---------------------------------------------------------------------------------------------------------------------
FORGE_FORGED_FILENAME = "<iris-forged>"

# Exact event names that are always a violation in forge mode (BLOCKED_ALWAYS / BLOCKED_NETWORK /
# BLOCKED_INTROSPECTION are folded in too): mutating ``os.*``, shutil, (un)pickling, threads, mmap, resource,
# raw code/function construction, signals, subprocess and every client-protocol connect event.
FORGE_BLOCKED = frozenset({
    "os.remove", "os.rmdir", "os.mkdir", "os.rename", "os.chmod", "os.chown", "os.lchown", "os.truncate", "os.utime",
    "os.symlink", "os.link", "os.mkfifo", "os.mknod", "os.chdir", "os.fchdir", "os.chroot", "os.putenv",
    "os.unsetenv", "os.add_dll_directory", "os.setxattr", "os.removexattr", "os.listxattr", "os.getxattr",
    "os.fork", "os.forkpty", "os.exec", "os.spawn", "os.posix_spawn", "os.system", "os.startfile", "os.kill",
    "os.killpg", "os.setuid", "os.setgid", "os.setsid", "os.setpgid", "os.nice",
    "_thread.start_new_thread", "_thread.start_joinable_thread", "threading.Thread.start",
    "resource.setrlimit", "resource.prlimit",
    "code.__new__", "function.__new__",
    "sys.addaudithook", "sys.setswitchinterval", "sys.monitoring.register_callback",
    "signal.pthread_kill", "signal.pthread_sigmask", "signal.signal", "signal.alarm",
    "subprocess.Popen", "multiprocessing.spawn", "pty.spawn", "webbrowser.open",
    "urllib.Request", "http.client.connect", "http.client.send", "smtplib.connect", "smtplib.send", "ftplib.connect",
    "ftplib.sendcmd", "imaplib.open", "poplib.connect", "telnetlib.Telnet.open", "ssl.wrap_socket",
    "tempfile.mkdtemp", "tempfile.mkstemp", "glob.glob", "glob.glob/2", "sqlite3.connect", "sqlite3.connect/handle",
    "ensurepip.bootstrap", "pdb.Pdb", "code.InteractiveInterpreter", "cpython.run_command", "cpython.run_file",
    "cpython.run_interactivehook", "cpython.run_module", "cpython.run_startup", "cpython.run_stdin",
})
# Whole families: any event starting with one of these is a violation.
FORGE_BLOCKED_PREFIXES = ("ctypes.", "winreg.", "msvcrt.", "_winapi.", "socket.", "gc.", "_posixsubprocess.",
                          "fcntl.", "termios.", "syslog.", "mmap.", "pickle.", "marshal.", "shutil.", "_imp.")
# Import-machinery modules: an ``import`` event naming one of these is refused EVEN in the debug "all imports" seam
# (SA-F2 finding 1: ``BuiltinImporter.load_module`` & friends reach the loaders without an import event of their own).
FORGE_LOADER_MODULES = frozenset({
    "_frozen_importlib", "_frozen_importlib_external", "_imp", "importlib._bootstrap",
    "importlib._bootstrap_external", "zipimport",
})
# Attribute reads that walk frames / code objects. CPython only audits some of these (``__code__``, ``__defaults__``,
# ``__kwdefaults__``, ``gi_*``/``cr_*``/``ag_*``, ``tb_frame``, ``f_*`` ...); ``__globals__`` / ``__closure__`` /
# ``cell_contents`` fire no event (known gap, see docs/plans/2026-11-21-forge-sandbox-notes.md).
FORGE_BLOCKED_GETATTR = frozenset({
    "f_back", "f_globals", "f_locals", "f_builtins", "f_code", "f_trace", "gi_frame", "gi_code", "gi_yieldfrom",
    "cr_frame", "cr_code", "cr_await", "ag_frame", "ag_code", "ag_await", "tb_frame", "__code__", "__defaults__",
    "__kwdefaults__", "__globals__", "__closure__", "__builtins__", "cell_contents", "co_code",
})
# Imports the interpreter may perform lazily after the hook is armed (codecs, strptime). Everything else that is not
# on the forge allowlist is refused, and dotted names are only accepted if listed.
FORGE_INTERNAL_IMPORTS = frozenset({
    "encodings", "encodings.utf_8", "encodings.ascii", "encodings.latin_1", "encodings.utf_16", "encodings.utf_16_le",
    "encodings.utf_16_be", "encodings.utf_32", "encodings.utf_32_le", "encodings.utf_32_be", "encodings.cp1252",
    "encodings.cp437", "encodings.hex_codec", "encodings.base64_codec", "encodings.punycode",
    "encodings.unicode_escape", "encodings.raw_unicode_escape", "encodings.charmap", "encodings.aliases",
    "encodings.utf_8_sig", "_strptime",
})


def forge_deny_events() -> frozenset:
    """Every exact audit event name the forge hook refuses unconditionally (the folded run_python sets included)."""
    return (frozenset(FORGE_BLOCKED) | frozenset(BLOCKED_ALWAYS) | frozenset(BLOCKED_NETWORK)
            | frozenset(BLOCKED_INTROSPECTION))


class ForgeControl:
    """The only handle that arms the one-shot compile/exec permission for the forged module's own code. The hook
    reads these through its closure; the object lives in the child's boot frame (never in a module global)."""

    def __init__(self) -> None:
        self._compile_ok = False
        self._exec_code = None

    def allow_compile(self, on: bool) -> None:
        self._compile_ok = bool(on)

    def expect_exec(self, code) -> None:
        self._exec_code = code


def make_forge_hook(scratch: Path | str, *, allowed_imports: Iterable[str], on_violation: Callable[[str], None],
                    max_opens: int = 16, debug_imports: Iterable[str] = (), debug_all_imports: bool = False,
                    debug_unblock: Iterable[str] = (), debug_off: Iterable[str] = ()
                    ) -> tuple[Callable[[str, tuple], None], ForgeControl]:
    """Build the forge audit hook. ``on_violation(reason)`` must terminate the process (the child bootstrap passes a
    function that reports the reason to the parent and calls ``os._exit(98)``); if it returns, ``PermissionError`` is
    raised as a last resort. ``debug_imports`` / ``debug_all_imports`` exist ONLY so the tests can exercise the audit
    layer underneath the import guard; they are reachable solely from ``sandbox_runner._run_forged_debug``.
    ``debug_unblock`` removes single entries from the deny sets (exact event names, prefixes or getattr names) so a
    test can prove that an entry is what stops an operation; ``debug_off=('audit-import',)`` makes the hook's own
    ``import`` rule a no-op so the other import layers can be tested alone."""
    from types import ModuleType
    root = Path(os.path.realpath(str(scratch)))
    imports = frozenset(allowed_imports) | FORGE_INTERNAL_IMPORTS | frozenset(debug_imports)
    all_imports = bool(debug_all_imports)
    unblock = frozenset(debug_unblock)
    import_rule_off = "audit-import" in frozenset(debug_off)
    loaders = FORGE_LOADER_MODULES
    blocked = forge_deny_events() - unblock
    prefixes = tuple(p for p in FORGE_BLOCKED_PREFIXES if p not in unblock)
    getattr_deny = frozenset(FORGE_BLOCKED_GETATTR) - unblock
    internals = frozenset(_FUNC_INTERNALS) - unblock
    forged_name = FORGE_FORGED_FILENAME
    ctl = ForgeControl()
    opens = [0]
    mod_type = ModuleType

    def violate(reason: str) -> None:
        on_violation(reason)
        raise PermissionError("sandbox: " + reason)  # only reached if on_violation returned

    def hook(event: str, args: tuple) -> None:
        if event == "import":
            name = args[0] if args else None
            if isinstance(name, str) and name in loaders:
                violate(f"import of {name!r} is not allowed (import machinery)")
            if all_imports or import_rule_off:
                return
            if not isinstance(name, str) or name not in imports:
                violate(f"import of {str(name)[:60]!r} is not on the allowlist")
            return
        if event == "compile":
            fn = args[1] if len(args) > 1 else None
            if ctl._compile_ok and fn == forged_name:
                return
            violate("compile of new code is not allowed")
        if event == "exec":
            code = args[0] if args else None
            if ctl._exec_code is not None and code is ctl._exec_code:
                ctl._exec_code = None
                return
            violate("exec of new code is not allowed")
        if event == "open":
            if not args:
                violate("open without a path")
            opens[0] += 1
            if opens[0] > max_opens:
                violate("too many file opens")
            if isinstance(args[0], int) or args[0] is None:
                violate("open by file descriptor is not allowed")
            if _is_network_path(args[0]):
                violate("network and device paths are not allowed")
            p = _norm(args[0])
            if p is None or not _inside(p, (root,)):
                violate("file access outside the scratch folder")
            mode = args[1] if len(args) > 1 else None
            flags = args[2] if len(args) > 2 else None
            if _is_write(mode, flags):
                try:
                    _refuse_hardlinked(p)
                except PermissionError as e:
                    violate(str(e))
            return
        if event == "object.__getattr__":
            if len(args) > 1 and args[1] in getattr_deny:
                violate(f"attribute {args[1]} is not allowed")
            return
        if event == "object.__setattr__" or event == "object.__delattr__":
            if len(args) > 1 and (args[1] in internals or isinstance(args[0], mod_type)):
                violate("changing function internals or module attributes is not allowed")
            return
        if event in ("os.listdir", "os.scandir"):
            if args and args[0] is not None:
                if _is_network_path(args[0]):
                    violate("network and device paths are not allowed")
                p = _norm(args[0])
                if p is None or not _inside(p, (root,)):
                    violate("directory listing outside the scratch folder")
            return
        if event in blocked or event.startswith(prefixes):
            violate(f"{event} is not allowed")

    return hook, ctl
