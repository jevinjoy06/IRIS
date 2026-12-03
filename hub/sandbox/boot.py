"""Child-side shim: ``python -I -c BOOTSTRAP <root> <script> <workdir> [flags]`` (see run_python).

Order matters: apply the Job Object / rlimits first (fail closed if they cannot be applied),
THEN install the audit hook, THEN run the user's script as ``__main__``. Exit code 97 means
the sandbox could not be set up and the script was NOT run.
"""
from __future__ import annotations

import argparse
import runpy
import sys
from pathlib import Path

EXIT_SANDBOX_FAILED = 97

# What run_python passes to ``-c``: put the repo root on sys.path (``-I`` drops cwd and PYTHONPATH), then call main.
BOOTSTRAP = "import sys; sys.path.insert(0, sys.argv[1]); from hub.sandbox.boot import main; main(sys.argv[2:])"


def parse(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="boot")
    p.add_argument("script")
    p.add_argument("workdir")
    p.add_argument("--network", action="store_true")
    p.add_argument("--allow-write", action="append", default=[])
    p.add_argument("--hub-db", default="", help="the hub's database file: refused even inside an allowed folder")
    p.add_argument("--hub-data", action="append", default=[],
                   help="a folder or file of the hub's own (data, code, keys): never written, even inside an allowed folder")
    p.add_argument("--memory-mb", type=int, default=1024)
    p.add_argument("--procs", type=int, default=4)
    p.add_argument("--cpu-seconds", type=int, default=20)
    p.add_argument("--no-limits", action="store_true", help="skip the Job Object (tests only)")
    # --- Tool Forge profile (hub/forge/sandbox_runner.py); `script` is then the child harness path (informational)
    p.add_argument("--forge", action="store_true")
    p.add_argument("--nonce", default="")
    p.add_argument("--fsize-kb", type=int, default=1024)
    p.add_argument("--max-opens", type=int, default=16)
    p.add_argument("--out-bytes", type=int, default=32 * 1024)
    p.add_argument("--stdio-bytes", type=int, default=8 * 1024)
    p.add_argument("--log-bytes", type=int, default=8 * 1024)
    # test seams, only ever passed by sandbox_runner._run_forged_debug
    p.add_argument("--debug-imports", default="")
    p.add_argument("--debug-no-audit", action="store_true")
    p.add_argument("--debug-unblock", default="", help="comma list of deny-set entries to remove (tests only)")
    p.add_argument("--debug-off", default="", help="comma list of layers to switch off: audit-import,guard,finder,machinery")
    p.add_argument("--debug-fail-limits", action="store_true")
    return p.parse_args(argv)


def protected_predicate():
    """The audit hook's read policy: the file-system protected list OR the autonomy gate's protected files, judged on
    the path the code actually opened (so a path built at run time is still refused)."""
    from hub.autonomy import gate
    from hub.tools.file_system import _in_attachment_store, is_protected
    _in_attachment_store(Path(__file__))      # warm the lazy imports now: the audit hook must not import anything later

    def check(p: Path) -> bool:
        return is_protected(p) or gate.is_protected_file(p)
    return check


def _setup(ns: argparse.Namespace) -> str:
    """Apply limits and install the audit hook. A separate function so that none of the policy objects
    (is_protected, the audit module) stay referenced from the frame that runs the user's code."""
    from hub.sandbox import audit, job
    if not ns.no_limits:
        ok, detail = job.apply_limits(ns.memory_mb << 20, ns.procs, ns.cpu_seconds)
        if not ok:
            sys.stderr.write(f"sandbox setup failed, script not run: {detail}\n")
            sys.exit(EXIT_SANDBOX_FAILED)
    is_protected = protected_predicate()
    root = str(Path(__file__).resolve().parents[2])
    sys.path[:] = [p for p in sys.path if p != root]  # user code must not import the hub by path
    hub_db = ns.hub_db or str(Path(root) / "hub" / "iris.db")
    audit.install([ns.workdir, *ns.allow_write], is_protected, network=ns.network,
                  hub_data=audit.hub_data_predicate(hub_db), read_only=audit.read_only_predicate(ns.hub_data))
    return str(Path(ns.script))


def _forge_setup(ns: argparse.Namespace):
    """Forge profile: limits FIRST (exit 97 if they cannot be applied, nothing else has run), then the harness is
    imported and the strict audit hook armed. The forged code is read only afterwards, by ``Session.serve``."""
    from hub.sandbox import audit, job
    if ns.debug_fail_limits:
        ok, detail = False, "simulated failure (test seam)"
    else:
        ok, detail = job.apply_limits(ns.memory_mb << 20, 1, ns.cpu_seconds, forge=True,
                                      fsize_bytes=ns.fsize_kb << 10)
    if not ok:
        sys.stderr.write(f"sandbox setup failed, forged code not run: {detail}\n")
        sys.exit(EXIT_SANDBOX_FAILED)
    if len(ns.nonce) < 32:
        sys.stderr.write("sandbox setup failed: missing nonce\n")
        sys.exit(EXIT_SANDBOX_FAILED)
    from hub.forge.child import harness
    dbg = [m for m in ns.debug_imports.split(",") if m]
    off = [m for m in ns.debug_off.split(",") if m]
    unblock = [m for m in ns.debug_unblock.split(",") if m]
    sess = harness.Session({"nonce": ns.nonce, "debug_imports": dbg, "debug_off": off, "out_cap": ns.out_bytes,
                            "stdio_cap": ns.stdio_bytes, "log_cap": ns.log_bytes})
    hook, ctl = audit.make_forge_hook(ns.workdir, allowed_imports=sess.allowed, on_violation=sess.violation,
                                      max_opens=ns.max_opens, debug_all_imports=sess.all_imports,
                                      debug_unblock=unblock, debug_off=off)
    sess.bind(ctl)
    root = str(Path(__file__).resolve().parents[2])
    sys.path[:] = [p for p in sys.path if p != root]
    if not ns.debug_no_audit:
        sys.addaudithook(hook)
    for name in [m for m in sys.modules if m == "hub" or m.startswith("hub.")]:
        del sys.modules[name]
    return sess


def main(argv: list[str]) -> None:
    ns = parse(argv)
    if ns.forge:
        _forge_setup(ns).serve()
        return
    script = _setup(ns)
    # The hook keeps its policy in closure constants; drop every hub.* module from sys.modules so sandboxed
    # code cannot reach (and monkey-patch) hub.sandbox.audit / hub.tools.file_system through it.
    for name in [m for m in sys.modules if m == "hub" or m.startswith("hub.")]:
        del sys.modules[name]
    sys.argv = [script]
    sys.path.insert(0, str(Path(script).parent))
    runpy.run_path(script, run_name="__main__")
