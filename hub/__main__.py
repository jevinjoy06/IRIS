import os
import sys

if len(sys.argv) > 1 and sys.argv[1] == "doctor":  # `python -m hub doctor [--json]`
    from hub.doctor import main as _doctor_main

    sys.exit(_doctor_main(sys.argv[2:]))

if len(sys.argv) > 1 and sys.argv[1] == "log":  # `python -m hub log --follow | --sessions | ...`
    from hub.logcli import main as _log_main

    sys.exit(_log_main(sys.argv[2:]))

if len(sys.argv) > 1 and sys.argv[1] == "trace":  # `python -m hub trace --last 20 | --stats | --slow 10`
    from hub.tracecli import main as _trace_main

    sys.exit(_trace_main(sys.argv[2:]))

if len(sys.argv) > 1 and sys.argv[1] == "auth":  # `python -m hub auth list|revoke|reset-owner|rotate-secret` (hub may be down)
    from hub.oauth.cli import main as _auth_main

    sys.exit(_auth_main(sys.argv[2:]))
if len(sys.argv) > 1 and sys.argv[1] == "keys":  # `python -m hub keys show | rotate` (hub may be down)
    from hub.keys_cli import main as _keys_main

    sys.exit(_keys_main(sys.argv[2:]))
if len(sys.argv) > 1 and sys.argv[1] == "backup":  # `python -m hub backup [--restore FILE | --list]`
    from hub.backup import main as _backup_main

    sys.exit(_backup_main(sys.argv[2:]))

if len(sys.argv) > 1 and sys.argv[1] == "move":  # `python -m hub move export --out F | import F | status` (hub stopped)
    from hub.move import main as _move_main

    sys.exit(_move_main(sys.argv[2:]))
if len(sys.argv) > 1 and sys.argv[1] == "report":  # `python -m hub report [--out DIR]` redacted bug-report zip
    from hub.report import main as _report_main

    sys.exit(_report_main(sys.argv[2:]))

if len(sys.argv) > 1 and sys.argv[1] == "memory":  # `python -m hub memory audit | purge --suspect [--yes]`
    from hub.memory_cli import main as _memory_main

    sys.exit(_memory_main(sys.argv[2:]))

if len(sys.argv) > 1 and sys.argv[1] == "autonomy":  # `python -m hub autonomy pause|resume|status|audit verify` (hub may be down)
    from hub.autonomy.cli import main as _autonomy_main

    sys.exit(_autonomy_main(sys.argv[2:]))

if len(sys.argv) > 1 and sys.argv[1] == "kill":  # `python -m hub kill [--status|--resume]` pauses autonomy+proactive+connectors, hub keeps running
    from hub.kill import main as _kill_main

    sys.exit(_kill_main(sys.argv[2:]))

if len(sys.argv) > 1 and sys.argv[1] == "forge":  # `python -m hub forge list|show|approve|reject|retire|export|import|status` (hub may be down)
    from hub.forge.cli import main as _forge_main

    sys.exit(_forge_main(sys.argv[2:]))

if len(sys.argv) > 1 and sys.argv[1] == "version":
    from hub.version import get_version

    print(get_version())
    sys.exit(0)

try:
    import uvicorn
    from dotenv import load_dotenv

    from hub import paths
except ImportError as exc:  # a fresh checkout: say what to do instead of printing a traceback
    print(f"[iris] a Python package the hub needs is missing ({exc.name}). Run: python scripts/setup.py   "
          f"(or: python -m pip install -r hub/requirements.txt) with the same Python: {sys.executable}",
          file=sys.stderr, flush=True)
    sys.exit(1)

production = paths.is_production()
if production:
    paths.ensure_env_file()  # first run: owner-only .env with a fresh token
paths.load_env_file()

from hub import move as _move

if _move.is_moved():  # `hub move export` marked this home as moved: never serve the same identity from two PCs
    print(f"[iris] refusing to start: {_move.moved_message()}", file=sys.stderr, flush=True)
    sys.exit(3)

_problem = paths.isolated_port_problem()
if _problem:
    print(f"[iris] refusing to start: {_problem}", file=sys.stderr, flush=True)
    sys.exit(2)
from hub import net_bind

_bind = net_bind.compute_bind_set()  # R4-01: loopback (+ the Tailscale address when the owner switched remote access on)
host = _bind["addrs"][0]
port = int(os.environ.get("HUB_PORT", str(paths.default_port())))

from hub import logs, safe_mode

if safe_mode.is_active():  # set by `iris-hub watch` after a crash loop
    _sm = safe_mode.status(detail=True)
    print(f"[iris] SAFE MODE: proactive and MCP are off. {_sm['reason']}. {_sm['last_error']}", flush=True)

print(f"[iris] hub log file: {logs.log_path()}  (tail it: python -m hub log --follow)", flush=True)

# Production: no auto-reload, no access-log noise. Dev keeps reload for hacking on the hub, except on Windows, where
# it is opt-in (IRIS_RELOAD=1) because a reloading hub cannot start subprocesses there: see paths.dev_reload.
# Dev reload watches ONLY the hub package: by default uvicorn watches the whole working directory, which
# includes .claude/worktrees (agent checkouts) and clients/, so any edit there restarted the hub and
# dropped every connected client.
_hub_dir = os.path.dirname(os.path.abspath(__file__))
_log_level = "info" if production else None
_reload = paths.dev_reload()
if _reload and sys.platform == "win32":
    print("[iris] IRIS_RELOAD=1: auto-reload is on, so tools that run a program will fail until you unset it",
          flush=True)
if _bind["host_override"]:
    # the expert HUB_HOST override: the plain single-host path, exactly as before
    net_bind.set_bound_hosts(_bind["addrs"])
    uvicorn.run("hub.server:app", host=host, port=port, reload=_reload,
                reload_dirs=[_hub_dir] if _reload else None, log_level=_log_level, proxy_headers=False)
else:
    net_bind.set_bound_hosts(_bind["addrs"])
    print(f"[iris] listening on {', '.join(_bind['addrs'])} port {port} ({_bind['reason']})", flush=True)
    _socks = net_bind.bind_sockets(_bind["addrs"], port)
    _up = {s.getsockname()[0] for s in _socks}
    _bind["addrs"] = [a for a in _bind["addrs"] if a in _up]  # what is REALLY bound (an address that could not bind is dropped)
    net_bind.set_bound_hosts(_bind["addrs"])
    _config = uvicorn.Config("hub.server:app", port=port, reload=_reload,
                             reload_dirs=[_hub_dir] if _reload else None, log_level=_log_level,
                             proxy_headers=False)  # SA2-06: X-Forwarded-For must never rewrite request.client (every limiter keys on it)
    _server = uvicorn.Server(_config)
    if _config.should_reload:
        from uvicorn.supervisors import ChangeReload

        ChangeReload(_config, target=_server.run, sockets=_socks).run()
    else:
        _rebind = {"asked": False}

        def _ask_restart(addrs):
            print(f"[iris] network addresses changed to {addrs}; restarting to rebind", flush=True)
            _rebind["asked"] = True
            _server.should_exit = True

        if production:  # only acts when a supervisor will restart us (net_bind.supervised); otherwise it stays idle
            net_bind.RebindWatcher(_bind["addrs"], _ask_restart).start()
        _server.run(sockets=_socks)
        if _rebind["asked"]:
            sys.exit(net_bind.RESTART_EXIT)
