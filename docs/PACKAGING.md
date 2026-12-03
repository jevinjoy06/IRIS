# IRIS packaging (Windows)

One NSIS installer (`IRIS-Setup-<version>.exe`) serves both roles. On first run the app asks:

* **This PC runs the IRIS hub** - creates a private Python runtime, offers Ollama and the models,
  starts the hub, and manages it from the tray.
* **Connect to my hub** - enter the hub address (Tailscale/LAN) and paste the token or import a
  pairing file (`scripts/pair.py`).

## Layout

| What | Where |
| --- | --- |
| App (read-only) | `%LOCALAPPDATA%\Programs\IRIS` (per-user) or `Program Files\IRIS` (per-machine) |
| Client config | `%APPDATA%\IRIS\config.json` (also window state) |
| Hub data | `%LOCALAPPDATA%\IRIS` : `iris.db`, `.env` (owner-only ACL), `models.json`, `backups\`, `logs\`, `runtime\`, `hub.pid` |
| Hub sources | `<install>\resources\hub-bundle\{hub,packaging}`, plus the few files under `clients\laptop` and `scripts` the hub loads |

Dev behaviour is unchanged: without `IRIS_ENV=production` (or `IRIS_HOME`) the hub keeps using
`hub/iris.db`, `hub/.env`, `hub/models.json`. `hub/paths.py` and `clients/laptop/electron/lib/paths.js`
own the resolution; both honour `IRIS_HOME` / `IRIS_CONFIG_DIR` overrides (used by tests).
A legacy `clients/laptop/config.json` is migrated to `%APPDATA%\IRIS\config.json` once, in dev builds.

## Build

```
cd clients/laptop && npm install
npm run package:dir     # unpacked app in dist/installer/win-unpacked (fast, no installer)
npm run package         # icons -> vite build -> stage hub -> NSIS installer -> checksums + size report
npm run smoke           # launches the unpacked app against a stub hub with a temp profile
python scripts/package_hub.py   # only the hub bundle + zip + SHA256SUMS.txt + size-report.txt
```
(`npm run package` also works from the repo root.) Everything lands in the gitignored `dist/`.

* Version = `clients/laptop/package.json` `version` (stamped to `hub/VERSION`; `/status` reports it).
* What ships from `hub/` is an allow-list (`ships` in `scripts/package_hub.py`): Python modules inside real packages plus the data files
  named in `HUB_DATA_FILES`. `hub/` is also a dev hub's data folder, so keys, databases, attachments and anything not named stay behind.
  A new data file must be added there; `tests/test_package_leak.py` fails when a tracked one is missing.
* A file the hub loads from outside `hub/` (the device helpers, the tool inventory) is named one by one in
  `OUTSIDE_HUB_FILES`. `tests/test_package_runtime_files.py` fails when a shipped module reads or imports a file that
  does not ship and is not listed there with the reason the hub works without it.
* Reproducible hub bundle: sorted file list, fixed zip timestamps, no timestamps in `MANIFEST.json`
  (identical inputs give an identical zip hash; tested). The Electron installer itself is not
  bit-for-bit reproducible (NSIS/asar embed build data).
* Hub dependencies are hash-pinned in `hub/requirements.lock.txt`. When `hub/requirements.txt`
  changes, regenerate (the release gates refuse a stale lock):
  `pip-compile --generate-hashes --strip-extras --output-file=hub/requirements.lock.txt hub/requirements.txt`
* Icons are generated (`tools/make-icons.js`, orb gradient from the app styling) into the
  gitignored `build-resources/`.

Measured on this machine (v1.0.0, Electron 33.4.11, unsigned):

| Artifact | Size |
| --- | --- |
| `IRIS-Setup-1.0.0.exe` | 78.99 MB |
| `win-unpacked/` (installed footprint) | ~271 MB |
| `hub-bundle/` | 0.76 MB |
| `iris-hub-1.0.0.zip` | 0.28 MB |

The hub's Python runtime and dependencies (~150 MB, hash-verified from PyPI) are downloaded on first run,
not shipped. Models are never bundled.

## Hub runtime (no Python required)

First run creates `%LOCALAPPDATA%\IRIS\runtime` with progress shown in the wizard:
1. A system Python >= 3.11 exists -> `python -m venv runtime\venv`.
2. Otherwise the python.org **embeddable** 3.13.0 zip is downloaded (SHA-256 pinned in `electron/lib/runtime.js`;
   the pin was taken from a download on 2026-11-19 - trust-on-first-use, python.org publishes no SHA-256 list),
   `import site` is enabled and pip is bootstrapped from a pinned, hash-checked wheel.
3. `pip install --require-hashes --no-deps -r hub/requirements.lock.txt`, then an import check.
It is re-run only when the lock file hash changes. Nothing is installed system-wide.

## Running the hub

`iris-hub` = `python packaging/hubctl.py` (the tray menu calls the same code):

```
hubctl.py start | stop | restart | status [--json]
hubctl.py backup [--list | --restore FILE|latest [--force]]    # also: python -m hub backup
hubctl.py doctor [--role hub]                                   # python -m hub doctor
hubctl.py models | pull MODEL --yes                             # Ollama models, sizes shown
hubctl.py autostart install|remove|status [--dry-run] [--yes]
hubctl.py firewall
```
`stop` acts only on the process IRIS recorded in `hub.pid`, and only after checking that it is the hub (it runs
`-m hub` and was created when the record says). It ends the hub and the hub's own helpers, not programs the hub opened.
A process that cannot be checked is left running. `status` believes an answer on the port only when the recorded hub is
the one listening, and `start` refuses if something else already answers there.

**Why a background process + Task Scheduler "at logon", not a Windows service:** the hub needs the
signed-in user's desktop session (clipboard, window control, audio), their GPU/Ollama and their
per-user Google/MCP credentials. A service runs in session 0 with none of that. `autostart install`
registers a per-user, non-elevated, 15 s-delayed `ONLOGON` task named "IRIS Hub"; it prompts first
(`--dry-run` just prints the schtasks command). The app also starts the hub when it opens on a hub PC.

**Models:** the wizard lists the configured models with approximate download sizes and a total, and
only downloads after an explicit confirm (`pull` refuses without `--yes` and refuses models not in
`models.json`). If Ollama is missing it opens ollama.com/download; it never installs silently.

**Network:** the hub binds `127.0.0.1` by default. For other devices bind to the Tailscale IP only
(`tailscale ip -4` -> `HUB_HOST` in `%LOCALAPPDATA%\IRIS\.env`, then restart) and, if you want a firewall
rule, scope it to `remoteip=100.64.0.0/10` (`hubctl.py firewall` prints it; it never runs it). Never bind
`0.0.0.0`; `hub doctor` FAILs on it in production.

## Production mode (`IRIS_ENV=production`, set by hubctl)

* No uvicorn auto-reload; no Vite dev-server CORS origins.
* `.env` created on first start with a fresh 256-bit token, owner-only ACL (`icacls /inheritance:r`).
* Logs rotate (5 MB x 3) in `%LOCALAPPDATA%\IRIS\logs` (existing `hub/logs.py`).
* SQLite backups: automatic once per day at startup and `python -m hub backup`; online-backup API,
  integrity-checked, atomic rename, newest 7 kept, owner-only permissions on the directory and files.
  `--restore` verifies the backup, refuses while the hub is up, and keeps `iris.db.pre-restore`.
* `python -m hub doctor` adds: data dir, bind address, token strength, `.env` ACL, backup freshness, version.
* Client/hub compatibility: `/status` returns `version`, `protocol`, `min_client_version`. The app
  checks at start and warns (notification + `window.irisApp.onCompat`): same major.minor = ok,
  minor differs = warn, major/protocol/min-version mismatch = error. Rules in `hub/version.py` and
  `electron/lib/compat.js` (mirrored; both unit-tested).

## Content-Security-Policy (client renderer)

One source: `buildPageCsp()` in `clients/laptop/electron/lib/csp.js`. `index.html` ships the production policy, and `vite-csp-plugin.js` rewrites it at build time (adding live-view `frame-src`/`media-src` from the catalog). Production: `default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self' data:; worker-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'`, with no `'unsafe-inline'`, no `eval`, no remote images and no `style-src-attr`. `style-src-attr 'unsafe-inline'` is deliberately absent: React sets inline styles through the CSSOM (`element.style.x = ...`), which CSP does not block, and the renderer has no `style="..."` markup, `<style>` element, `innerHTML` or `setAttribute('style')` (`clients/laptop/test/csp.test.mjs` scans `src/` and the HTML files). Verified in Electron: the built page renders with elements carrying CSSOM styles and zero violations.

- **Dev only**: `npm run dev` (Vite) adds `'unsafe-inline'` to `script-src` and `style-src` (the React refresh preamble and HMR style tags need it). The production build never has it; `test/csp.test.mjs` runs both builders and scans `dist/index.html` for inline scripts.
- **connect-src**: the page meta allows `ws: wss: http: https:` because the hub URL is user config. The main process adds a second header (`applyHubCsp`, intersected with the meta) pinning `connect-src` to `'self'` plus the configured hub origin, and `frame-ancestors 'none'` on top-level documents (not on subframe responses, so live embeds still load).
- **Other windows**: `electron/capture.html` and `electron/onboarding.html` use `script-src 'self'` and `style-src 'self'` (`capture.js`, `capture.css`, `onboarding.css`; no inline style attributes).
- **Residual**: `public/offline.html` (the service worker's offline page) keeps an inline `<style>` with `style-src 'unsafe-inline'` and has no script. A hub-served PWA gets its CSP from the same meta; the hub's own response headers are not changed by this.

## App behaviour

Single-instance lock, tray icon (show, hub start/stop/restart/logs, start-at-login, version check, quit;
the window close button hides to tray), `iris://open|command|ambient` deep links (focus only; nothing
privileged is reachable from a URL), `--hidden` for start-at-login. `electron/lib/auth.js`
`ensureCredential()` is the stub for the auth engineer's device flow (today: pasted token, config, pair file).

## Install, upgrade, uninstall

* Install: run the exe (per-user, no admin; the wizard offers all-users, which elevates).
* Upgrade: run the newer installer over the old one. User data in `%APPDATA%\IRIS` and
  `%LOCALAPPDATA%\IRIS` is untouched; the lock hash change triggers a dependency refresh at next run.
* Uninstall: stops the hub (the recorded and checked process), removes the "IRIS Hub" logon task, and **keeps your data**.
  An interactive uninstall asks whether to also delete data (default No); silent uninstall always keeps it.
  Manual wipe: delete `%APPDATA%\IRIS` and `%LOCALAPPDATA%\IRIS`.

## Auto-update

`electron-updater` against GitHub Releases (`electron-builder.yml` `publish:` block; `latest.yml` is produced
by every build). It is **off** until you set `"iris": { "updatesEnabled": true }` in
`clients/laptop/package.json` after the first release exists. It also requires a packaged app and
`config.json` `auto_update != false`; `IRIS_NO_UPDATE=1` disables it. Unsigned builds can auto-update,
but Windows will show SmartScreen again for new installers you download by hand.

## Code signing

Builds are **unsigned by default**, so Windows SmartScreen shows "Windows protected your PC / Unknown publisher"
and the first users must click More info -> Run anyway. Reputation builds with downloads even for signed OV
certificates; EV certificates and Azure Trusted Signing get it immediately.
* Authenticode certificate: set `CSC_LINK` (path or base64 of the .pfx) and `CSC_KEY_PASSWORD` in the
  environment. No config change.
* Azure Trusted Signing: uncomment `win.azureSignOptions` in `electron-builder.yml` and provide
  `AZURE_TENANT_ID`, `AZURE_CLIENT_ID`, `AZURE_CLIENT_SECRET` (a service principal with the signing role).
Not tested here: no certificate was available.

## Troubleshooting

* Hub will not start: `hubctl.py status --json`, then `%LOCALAPPDATA%\IRIS\logs\hub.out.log` and `hub.log`.
* "something already answers on ... port": another hub (e.g. a dev hub) owns 7865; stop it or change `HUB_PORT`.
* Runtime install fails: re-run the wizard step (or delete `%LOCALAPPDATA%\IRIS\runtime`); pip output is in the error.
  Behind a proxy set `HTTPS_PROXY`.
* Antivirus quarantines the embeddable Python or `schtasks`: allow-list `%LOCALAPPDATA%\IRIS\runtime`.
* Client says "version mismatch": update the older side (app installer or hub bundle).

## What was verified vs not

Verified here (Windows 11): `package:dir` and the full NSIS build, the smoke test on the unpacked app
(UI loads, preload bridge, config from a temp `%APPDATA%`-style dir, version compat against a stub hub),
the staged hub bundle started via `hubctl.py` on a non-default port with a temp data dir (health, `/status`
version, daily backup, doctor, stop), unit tests for paths, migration, runtime bootstrap (mocked pip/network),
checksums/manifest, backups, version compat.
**Not** verified: running the NSIS installer (it writes HKCU keys and shortcuts, deliberately not done on a
dev machine), the uninstaller macro, the tray menu and onboarding wizard UI by hand, the real embeddable-Python
download path end-to-end, `autostart install` for real (only `--dry-run` and mocked), auto-update (flag off),
signing, per-machine install and ARM64.

Static check of the installer scripts (2026-11-20, nothing installed): `scripts/setup.py --dry-run` against a scratch `IRIS_ROOT` writes no files and reports every step as `[dry]`; `package_hub.py --check-lock` says the lock is current; `installer.nsh` uninstall keeps user data on silent uninstall and only deletes `%LOCALAPPDATA%\IRIS` and `%APPDATA%\IRIS` after an explicit Yes; `electron-builder.yml` is per-user with `deleteAppDataOnUninstall: false`. Still to do by hand: a real install and uninstall on a clean VM.
