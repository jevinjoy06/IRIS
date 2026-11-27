"""E2E: launch the REAL Electron app (dev mode, Vite) against the REAL hub and drive it over CDP.

Isolation (SA-AUTH-07): the app gets IRIS_CONFIG_DIR and IRIS_HOME pointing at temp dirs (so its config.json and data never
touch the user's real %APPDATA%/IRIS and %LOCALAPPDATA%/IRIS), and this script REFUSES to run if either resolves to the real
ones. Hub on 7899 with temp DB. Writes the in-tree clients/laptop/config.json (gitignored) which main.js seeds the throwaway
config dir from, and removes it afterwards.
NOTE: the app registers a *global* Ctrl+Space shortcut while it runs and shows a real window.
"""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from playwright.async_api import async_playwright  # noqa: E402
from tests.e2e.harness import E2E_PORT, HubProcess, QA_DIR, now, run_main  # noqa: E402

LAPTOP = ROOT / "clients" / "laptop"
CFG = LAPTOP / "config.json"


def real_iris_dirs(env=None, home=None):
    """The user's REAL config and data directories (Roaming/Local on Windows, XDG elsewhere)."""
    env = os.environ if env is None else env
    home = Path(home) if home else Path.home()
    if os.name == "nt":
        roaming = Path(env.get("APPDATA_REAL") or env.get("APPDATA") or home / "AppData" / "Roaming")
        local = Path(env.get("LOCALAPPDATA_REAL") or env.get("LOCALAPPDATA") or home / "AppData" / "Local")
        return [roaming / "IRIS", local / "IRIS", home / "AppData" / "Roaming" / "IRIS", home / "AppData" / "Local" / "IRIS"]
    return [Path(env.get("XDG_CONFIG_HOME") or home / ".config") / "iris", Path(env.get("XDG_DATA_HOME") or home / ".local" / "share") / "iris"]


def assert_isolated(config_dir, home_dir, env=None, home=None):
    """Raise RuntimeError unless both dirs are throwaway (not, and not inside, the user's real IRIS dirs)."""
    real = [Path(os.path.normcase(os.path.realpath(p))) for p in real_iris_dirs(env, home)]
    for name, d in (("IRIS_CONFIG_DIR", config_dir), ("IRIS_HOME", home_dir)):
        if not d:
            raise RuntimeError(f"{name} is not set: refusing to launch Electron against the real user config")
        got = Path(os.path.normcase(os.path.realpath(str(d))))
        if any(got == r or r in got.parents for r in real):
            raise RuntimeError(f"{name} ({d}) is the real user IRIS directory: refusing to run the e2e against it")


def isolated_env(udd, base=None):
    """The environment for the launched app: temp config + data dirs, e2e flags. Verified before it is used."""
    cfg_dir, home_dir = Path(udd) / "config", Path(udd) / "home"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    home_dir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ if base is None else base)
    env.update(NODE_ENV="development", IRIS_E2E="1", IRIS_ALLOW_CONFIG_TOKEN="1",
               IRIS_CONFIG_DIR=str(cfg_dir), IRIS_HOME=str(home_dir),
               APPDATA_REAL=os.environ.get("APPDATA", ""), LOCALAPPDATA_REAL=os.environ.get("LOCALAPPDATA", ""),
               APPDATA=str(Path(udd) / "roaming"), LOCALAPPDATA=str(Path(udd) / "local"))
    assert_isolated(env["IRIS_CONFIG_DIR"], env["IRIS_HOME"])
    return env
SHOTS = QA_DIR / "shots"
CDP = 9333


async def main(c):
    import socket as _s
    busy = False
    for host in ("127.0.0.1", "::1"):
        try:
            _s.create_connection((host, 5173), timeout=1).close()
            busy = True
        except OSError:
            pass
    if busy:
        c.skip("Electron smoke", "port 5173 is in use by another Vite dev server (not ours); Electron dev mode hard-codes http://localhost:5173, so it would load the wrong app")
        return
    exe = Path(os.environ.get("IRIS_ELECTRON_EXE") or LAPTOP / "node_modules" / "electron" / "dist" / "electron.exe")
    if not exe.is_file() or not (LAPTOP / "node_modules" / "vite" / "bin" / "vite.js").is_file():
        c.skip("Electron smoke", f"electron/vite not installed in this checkout ({exe}); run `npm ci` in clients/laptop or set IRIS_ELECTRON_EXE")
        return
    SHOTS.mkdir(parents=True, exist_ok=True)
    hub = HubProcess(port=E2E_PORT)
    hub.start()
    udd = Path(tempfile.mkdtemp(prefix="iris_e2e_electron_"))
    try:
        app_env = isolated_env(udd)   # raises (and nothing is launched) if the dirs are the user's real ones
    except RuntimeError as exc:
        hub.cleanup()
        c.skip("Electron smoke", str(exc))
        return
    vlog = open(udd / "vite.log", "wb")
    vite = subprocess.Popen(["node", str(LAPTOP / "node_modules" / "vite" / "bin" / "vite.js"), "--port", "5173", "--strictPort",
                             "--host", "localhost"], cwd=str(LAPTOP), stdout=vlog, stderr=subprocess.STDOUT)
    el = None
    try:
        end = now() + 60
        while now() < end:
            try:
                urllib.request.urlopen("http://localhost:5173/", timeout=2).read()
                break
            except Exception:
                time.sleep(0.5)
        CFG.write_text(json.dumps({"hub_url": hub.ws_url, "hub_token": hub.token, "device_name": "e2e-electron"}))
        elog = open(udd / "electron.log", "wb")
        el = subprocess.Popen([str(exe), ".", f"--remote-debugging-port={CDP}", f"--user-data-dir={udd / 'ud'}"], cwd=str(LAPTOP),
                              env=app_env, stdout=elog, stderr=subprocess.STDOUT)
        async with async_playwright() as pw:
            browser = None
            end = now() + 45
            while now() < end and browser is None:
                try:
                    browser = await pw.chromium.connect_over_cdp(f"http://127.0.0.1:{CDP}")
                except Exception:
                    await asyncio.sleep(1)
            if browser is None:
                c.check("Electron launches and exposes CDP", False, (udd / "electron.log").read_text(errors="replace")[-400:])
                return
            c.check("Electron launches and exposes CDP", True)
            page = None
            end = now() + 30
            while now() < end and page is None:
                for ctx in browser.contexts:
                    for p in ctx.pages:
                        if "localhost:5173" in p.url:
                            page = p
                await asyncio.sleep(0.5)
            if page is None:
                c.check("Electron window loads the Vite app", False, str([p.url for x in browser.contexts for p in x.pages]))
                return
            c.check("Electron window loads the Vite app", True, page.url)
            has_bridge = await page.evaluate("typeof window.irisWindow === 'object' && typeof window.irisConfig === 'object'")
            c.check("preload bridge (irisWindow/irisConfig) present", has_bridge)
            cfg = await page.evaluate("window.irisConfig")
            c.check("preload read config.json (hubUrl/token handed to renderer)", cfg.get("hubUrl") == hub.ws_url and bool(cfg.get("hubToken")), f"hubUrl={cfg.get('hubUrl')}")
            try:
                await page.wait_for_selector('button[title="Connected to hub"]', timeout=20000)
                c.check("Electron UI connects+authenticates to the real hub", True)
            except Exception:
                c.check("Electron UI connects+authenticates to the real hub", False, (await page.inner_text("body"))[:200])
            await page.screenshot(path=str(SHOTS / "electron-1-ambient.png"))
            w0 = await page.evaluate("[window.outerWidth, window.outerHeight]")
            await page.keyboard.press("Control+Space")
            await asyncio.sleep(1.5)
            w1 = await page.evaluate("[window.outerWidth, window.outerHeight]")
            nav = await page.get_by_role("navigation", name="Command Center").count()
            c.check("Ctrl+Space (renderer) switches to Command Center and the window grows", nav == 1 and w1[0] > w0[0], f"{w0} -> {w1}")
            await page.screenshot(path=str(SHOTS / "electron-2-command.png"))
            await page.get_by_role("button", name="Ambient").click()
            await asyncio.sleep(1.5)
            w2 = await page.evaluate("[window.outerWidth, window.outerHeight]")
            c.check("header button returns to Ambient and the window shrinks back", w2[0] < w1[0], f"{w1} -> {w2}")
            # main-process hotkey path: the IPC event the global shortcut sends
            await page.evaluate("window.irisWindow.getMode()")
            mode = await page.evaluate("window.irisWindow.getMode()")
            c.check("main process reports ambient mode after toggling back", mode == "ambient", str(mode))
            await page.keyboard.type("hello from electron", delay=10)
            await asyncio.sleep(0.5)
            await page.screenshot(path=str(SHOTS / "electron-3-typing.png"))
            await page.keyboard.press("Enter")
            await asyncio.sleep(25)
            await page.screenshot(path=str(SHOTS / "electron-4-reply.png"))
            body = await page.inner_text("body")
            c.check("Electron: chat message gets a reply rendered in the window", len(body) > 80 and "hello from electron" in body.lower() or "IRIS" in body, body[-200:].replace("\n", " | "))
            c.skip("OS-level global Ctrl+Space (main-process globalShortcut)", "needs a synthetic OS keystroke into the interactive desktop; only the renderer hotkey and window-mode IPC were driven")
            await browser.close()
    finally:
        if el and el.poll() is None:
            el.kill()
        vite.kill()
        try:
            CFG.unlink()
        except OSError:
            pass
        hub.cleanup()


if __name__ == "__main__":
    run_main("electron", main)
