"""Pytest configuration and shared fixtures."""
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("IRIS_RESIDENCY_ROUTING", "0")  # tests must not hit a real /api/ps
os.environ.setdefault("IRIS_OLLAMA_HEALTH", "0")  # canary/degraded machinery is opt-in per test
os.environ.setdefault("IRIS_PROACTIVE", "0")  # tests build ProactiveRuntime explicitly
os.environ.setdefault("IRIS_GPU_YIELD", "0")  # a real GPU lease on this machine must not change unit tests
os.environ.setdefault("IRIS_LABS", "1")  # labs features are tested as built; tests/test_labs.py flips it per test
os.environ.setdefault("IRIS_TRACE", "0")  # trace rows are opt-in per test (never write the real DB)
os.environ.setdefault("IRIS_GPU_COURTESY", "0")  # tests inject a runner; never poll real nvidia-smi
WORKTREE_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(WORKTREE_ROOT))

# Mock hardware dependencies that aren't installed in CI
sys.modules["pyttsx3"] = MagicMock()
# Use the real packages when installed (offline voice tests need them); stub otherwise.
for _name in ("webrtcvad", "openwakeword", "openwakeword.model", "sounddevice"):
    try:
        __import__(_name)
    except Exception:
        sys.modules[_name] = MagicMock()

from hub import memory, ollama_guard

ollama_guard.install_if_enabled()  # IRIS_FORBID_OLLAMA=1 (CI/staging): any connect to :11434 raises RealOllamaForbidden

_connect_durable = memory._connect


def _connect_without_fsync():
    """Test databases are throwaway: do not wait for the disk on every statement. Creating the schema commits each
    table on its own, which was most of the suite's run time (far more on a CI runner's disk)."""
    conn = _connect_durable()
    try:
        conn.execute("PRAGMA synchronous=OFF")
    except sqlite3.DatabaseError:
        pass  # a deliberately damaged database: the test reads the error from its own first query
    return conn


memory._connect = _connect_without_fsync


@pytest.fixture
def temp_db():
    """Create a temporary SQLite database for testing.

    Each DB gets its OWN directory: files that live "beside the database" (hub/kill.py's kill_state.json, ...) must not
    be shared through the system temp dir, or parallel xdist workers (and stale files) clobber one another.
    """
    import shutil

    db_dir = Path(tempfile.mkdtemp(prefix="iris-testdb-"))
    db_path = db_dir / "test.db"

    prev = memory._DB_PATH
    memory._DB_PATH = db_path
    memory.init_db()

    yield db_path

    memory._DB_PATH = prev

    import time
    time.sleep(0.1)

    shutil.rmtree(db_dir, ignore_errors=True)


@pytest.fixture(scope="session", autouse=True)
def _never_touch_real_db(tmp_path_factory):
    """Point memory at a throwaway DB for the whole run.

    Tests that call the agent runner / activity log without the ``temp_db`` fixture used to write fake tasks
    ("whats the weather", web_fetch https://x.y, ...) into the developer's REAL hub/iris.db, where a live hub
    showed them as random tasks. Nothing in the suite may write to the real database.
    """
    path = tmp_path_factory.mktemp("iris-test-db") / "iris-tests.db"
    prev = memory._DB_PATH
    memory._DB_PATH = path
    memory.init_db()
    yield path
    memory._DB_PATH = prev


@pytest.fixture(autouse=True)
def _db_guard(_never_touch_real_db):
    """Several fixtures reset ``memory._DB_PATH = None`` on teardown, which would point the NEXT test at the
    real hub/iris.db. Re-assert the throwaway path before and after every test."""
    if memory._DB_PATH is None:
        memory._DB_PATH = _never_touch_real_db
    yield
    if memory._DB_PATH is None:
        memory._DB_PATH = _never_touch_real_db


@pytest.fixture
def client(temp_db):
    """Create a FastAPI TestClient with a temporary database."""
    from fastapi.testclient import TestClient
    from hub.server import app

    return TestClient(app)


TEST_TOKEN = "test-Hs4Wc8Rn2Jv7Qy5Kb9Ld3Xf6Mg1Zp0TaEuOiNk"


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "no_auto_auth: do not inject IRIS_TOKEN / Authorization into TestClients"
    )
    config.addinivalue_line("markers", "defense: adversarial / red-team case (tests/test_forge_adversarial.py, tests/test_forge_chaos.py): an attack that must be refused")
    config.addinivalue_line("markers", "requires_ffmpeg: skipped when no ffmpeg binary is available")
    config.addinivalue_line("markers", "slow: randomized/chaos/soak/fuzz or otherwise long test; excluded from the fast Linux CI lane "
                                       "(-m 'not slow'), always run by the full suite. Set is tests/ci_slow_files.txt")
    config.addinivalue_line("markers", "fast_security: quick auth/approval/autonomy-gate/injection smoke kept in the cheap lane "
                                       "even though its file is slow. Set is tests/ci_fast_security.txt")
    config.addinivalue_line("markers", "windows_only: needs real Windows behaviour; excluded from the Linux CI lane. "
                                       "Set is WINDOWS_ONLY_FILES in tests/conftest.py")


# Cost-aware CI (docs/ci-cost.md): the cheap staging lane runs `pytest -m "not slow and not windows_only"` on Linux; the
# full Windows suite (no -m filter) still runs everything. Markers are applied by FILE here so no test file is edited;
# `@pytest.mark.slow` / `@pytest.mark.windows_only` on a single test or class works too.
def _load_path_list(name: str) -> frozenset:
    """Entries of a tests/<name> list (one per line, `#` comments). Paths are relative to tests/, forward slashes."""
    path = Path(__file__).with_name(name)
    lines = (ln.split("#", 1)[0].strip() for ln in path.read_text(encoding="utf-8").splitlines())
    return frozenset(ln for ln in lines if ln)


def _load_slow_files() -> frozenset:
    """Paths (relative to tests/) listed in tests/ci_slow_files.txt. Matched by path, never by basename."""
    return _load_path_list("ci_slow_files.txt")


def _load_fast_security() -> frozenset:
    """tests/ci_fast_security.txt: `path` (whole file) or `path::test_function` (all params of one test) that stay in
    the fast lane even though their file is slow-marked. Carries the `fast_security` marker."""
    return _load_path_list("ci_fast_security.txt")


def _tests_relpath(nodeid: str) -> str:
    """'tests/security/test_x.py::t[p]' -> 'security/test_x.py' (forward slashes, relative to tests/)."""
    f = nodeid.split("::", 1)[0].replace("\\", "/")
    return f[len("tests/"):] if f.startswith("tests/") else f


def _is_fast_security(rel: str, nodeid: str, entries: frozenset) -> bool:
    if rel in entries:
        return True
    parts = nodeid.split("::", 1)
    func = parts[1].split("[", 1)[0].split("::")[-1] if len(parts) > 1 else ""
    return f"{rel}::{func}" in entries


SLOW_FILES = _load_slow_files()
FAST_SECURITY = _load_fast_security()
WINDOWS_ONLY_FILES = frozenset()  # fill from the first fast-lane Linux run; see docs/ci-cost.md


def _apply_cost_markers(items):
    for it in items:
        rel = _tests_relpath(it.nodeid)
        if _is_fast_security(rel, it.nodeid, FAST_SECURITY):
            it.add_marker(pytest.mark.fast_security)  # always in the cheap lane (a small auth/approval/gate/injection smoke)
        elif rel in SLOW_FILES:
            it.add_marker(pytest.mark.slow)
        if rel in WINDOWS_ONLY_FILES:
            it.add_marker(pytest.mark.windows_only)


def pytest_addoption(parser):
    parser.addoption("--shard", default="", metavar="I/N",
                     help="CI sharding: run only shard I of N (1-based). Whole test files are assigned to shards by "
                          "greedy balancing on test count, so module-scoped fixtures stay together.")


def _shard_spec(config):
    raw = config.getoption("--shard") or ""
    if not raw:
        return None
    try:
        i, n = (int(x) for x in raw.split("/"))
    except ValueError:
        raise pytest.UsageError(f"--shard expects I/N, got {raw!r}") from None
    if not 1 <= i <= n:
        raise pytest.UsageError(f"--shard {raw}: need 1 <= I <= N")
    return i, n


def shard_files(counts: dict, n: int) -> dict:
    """file -> shard index (0-based). Largest files first onto the lightest shard; deterministic (ties by name), so
    every xdist worker computes the same split."""
    load = [0] * n
    out = {}
    for f, c in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        k = min(range(n), key=lambda j: (load[j], j))
        out[f] = k
        load[k] += c
    return out


def pytest_collection_modifyitems(config, items):
    spec = _shard_spec(config)
    if spec:
        i, n = spec
        counts: dict = {}
        for it in items:
            counts[it.nodeid.split("::", 1)[0]] = counts.get(it.nodeid.split("::", 1)[0], 0) + 1
        owner = shard_files(counts, n)
        keep = [it for it in items if owner[it.nodeid.split("::", 1)[0]] == i - 1]
        drop = [it for it in items if owner[it.nodeid.split("::", 1)[0]] != i - 1]
        if drop:
            config.hook.pytest_deselected(items=drop)
        items[:] = keep
    _apply_cost_markers(items)
    _skip_without_ffmpeg(items)


def _skip_without_ffmpeg(items):
    import shutil
    if os.environ.get("IRIS_FFMPEG") or shutil.which("ffmpeg"):
        return
    skip = pytest.mark.skip(reason="ffmpeg not installed")
    for item in items:
        if "requires_ffmpeg" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def _live_ingest_socket_guard(request, monkeypatch):
    """test_live_ingest_*: any connect to a non-loopback address is a test failure (no real network, ever)."""
    if not request.module.__name__.rsplit(".", 1)[-1].startswith("test_live_ingest"):
        yield
        return
    import socket
    real = socket.socket.connect

    def guarded(self, address, *a, **k):
        host = address[0] if isinstance(address, tuple) else address
        if isinstance(host, str) and host not in ("127.0.0.1", "::1", "localhost"):
            raise AssertionError(f"live-ingest test tried a real network connect to {host!r}")
        return real(self, address, *a, **k)

    monkeypatch.setattr(socket.socket, "connect", guarded)
    yield


@pytest.fixture(autouse=True)
def _isolate_local_env(monkeypatch):
    """Tests must not depend on the developer's own hub/.env.

    hub modules call load_dotenv(hub/.env, override=True) at import, so a real install's HUB_DEVICE_NAME,
    HUB_HOST, FILE_SYSTEM_ROOT or search key leaks into the process and changes behavior (e.g. the hub's own
    device name is 'desktop', not the default 'hub'). Reset them to the defaults the tests assume.
    """
    for key in ("HUB_DEVICE_NAME", "HUB_HOST", "HUB_PORT", "FILE_SYSTEM_ROOT", "TAVILY_API_KEY",
                "IRIS_ALLOWED_ORIGINS", "IRIS_PUBLIC_ORIGIN", "IRIS_GOOGLE_DIR",
                # a shell that exports an isolated-hub setup (IRIS_ISOLATED/HUB_PORT/IRIS_HOME) must not change unit
                # tests; tests that need these set them explicitly via monkeypatch.setenv
                "IRIS_HOME", "IRIS_ISOLATED", "IRIS_ENV", "IRIS_DATA_DIR", "IRIS_DB",
                "IRIS_PROFILE", "IRIS_STAGING"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def _no_real_process_control(monkeypatch):
    """R14 safety net: ``ollama_auto_restart`` defaults on, so no test may ever reach taskkill/Popen for real."""
    from hub import ollama_health

    def _boom(*a, **k):
        raise AssertionError("a test tried to control a real process: " + repr(a[:1]))
    monkeypatch.setattr(ollama_health, "_run_cmd", _boom)
    monkeypatch.setattr(ollama_health, "_spawn", _boom)
    yield
    ollama_health.reset()


@pytest.fixture(autouse=True)
def _no_leftover_confirmation_hooks():
    """The server lifespan installs process-global approval hooks and never removes them. Left in place, the
    "nobody is here" probe stretches a later test's short confirmation timeout to 600 s."""
    from hub import pending_confirmations
    pending_confirmations.set_router(None)
    pending_confirmations.set_card_route(None)
    yield


@pytest.fixture(autouse=True)
def _fresh_lane():
    """R05: the process-default lane remembers when the last foreground turn ended (5 s quiet window); never
    leak that between tests."""
    from hub.autonomy import lane
    prev = lane.set_default(lane.Lane())
    yield
    lane.set_default(prev)


@pytest.fixture(autouse=True)
def _reset_conversations():
    """The live-conversation registry is process-global; never leak it between tests."""
    from hub import conversation
    conversation._live.clear()
    conversation._by_ws.clear()
    yield
    conversation._live.clear()
    conversation._by_ws.clear()


@pytest.fixture(autouse=True)
def _auth_env(request, monkeypatch):
    """Give every test an authenticated hub by default.

    Sets IRIS_TOKEN and makes every TestClient send the matching Bearer header
    (the hub accepts it on REST and on WebSocket upgrades) unless the test is
    marked ``no_auto_auth`` (tests/test_auth.py manages auth itself).
    """
    from fastapi.testclient import TestClient
    from hub import auth

    auth.reset_state()
    monkeypatch.setenv("IRIS_ALLOWED_HOSTS", "testserver")  # TestClient's default Host (SA-AUTH-02 Host allow-list)

    async def _no_sleep(delay):  # the failed-auth tarpit must not slow the suite
        auth.TEST_SLEPT.append(delay)
    monkeypatch.setattr(auth, "_sleep", _no_sleep)
    from hub.oauth import routes as _oauth_routes
    monkeypatch.setattr(_oauth_routes, "_storm_sleep", _no_sleep)  # the pairing storm delay (SA2-01) likewise
    auth.TEST_SLEPT.clear()
    if request.node.get_closest_marker("no_auto_auth"):
        monkeypatch.delenv("IRIS_TOKEN", raising=False)
        yield
        auth.reset_state()
        return

    monkeypatch.setenv("IRIS_TOKEN", TEST_TOKEN)
    orig_init = TestClient.__init__

    def init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        self.headers["Authorization"] = f"Bearer {TEST_TOKEN}"

    monkeypatch.setattr(TestClient, "__init__", init)
    yield
    auth.reset_state()


@pytest.fixture(autouse=True)
def _tool_router_off_except_router_tests(request, monkeypatch):
    """The tool router narrows what the model is OFFERED (and refuses calls to tools that were not offered). Gate, autonomy and
    runner tests drive the runner with scripted tool calls for generic goals and must see the full catalog, so the router is off
    by default in the suite; tests/test_router*.py exercise it explicitly and keep the production default (on)."""
    name = getattr(request.module, "__name__", "")
    if not name.rsplit(".", 1)[-1].startswith("test_router"):
        monkeypatch.setenv("IRIS_TOOL_ROUTER", "0")
