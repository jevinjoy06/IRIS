# Troubleshooting

Start with the doctor. It checks most of what can go wrong and prints the fix next to each problem.

```bash
npm run doctor                 # or: python -m hub doctor
```

Add `--json` for a machine-readable result. On a second device, `python -m hub doctor --role client` checks the client side. If you use the installer, `python packaging/hubctl.py doctor` runs the same checks.

## Reading the doctor output

Each line starts with PASS, WARN, FAIL or INFO, then the check name, what it found, and the fix. The last line is a summary such as "N passed, N warning(s), N failed". The exit code is non-zero when anything FAILs.

- **FAIL** stops IRIS from working properly. Fix these first.
- **WARN** works but is not ideal, for example a model is missing and a fallback is being used.
- **INFO** is only a fact, such as the hub already running.

The doctor checks Python, packages, Node, the token, file permissions, the port, Ollama, each model, whether Ollama actually answers, GPU memory, disk space, logs, Google, Tailscale, voice models, backups and git state.

## The app says it can't reach the hub

Banner: "Can't reach the IRIS hub". The app retries by itself.

- Start the hub: `npm run hub` (leave the window open). With the installer, use the tray menu, Start hub.
- Check it is up: `python packaging/hubctl.py status --json`, or open `http://localhost:7865/status` in a browser.
- Port in use: `npm run hub` says "port 7865 is busy" (the installer's hub says "something already answers on ... port") when another hub, often a dev copy, or another program owns the port. Stop it, or set `HUB_PORT` in `hub/.env`. The doctor shows "Port 7865: in use by another program".
- On a second device, the address in `config.json` must be the hub's Tailscale address, and Tailscale must be running on both machines. Run `tailscale status`.
- Hub will not start with the installer: read `%LOCALAPPDATA%\IRIS\logs\hub.out.log` and `hub.log`.

## A fresh install from source does not start

- "Node ... is too old": the app needs Node.js 22.12 or newer. Install the current LTS from nodejs.org and open a new terminal.
- "could not launch ollama": install Ollama from ollama.com/download, then open a new terminal.
- "a Python package the hub needs is missing": run `python scripts/setup.py` with the same Python that starts the hub.
- "Port 5173 is already in use" when starting the app: another dev server owns it. Close it and run `npm run client` again.

## "The hub did not accept this app's token" (token mismatch)

The app and the hub hold different secrets.

```bash
python scripts/setup.py
```

It makes every config match `hub/.env`. On a second device, pair again with `python scripts/pair.py` on the hub and `py scripts/setup.py --client-only` on the device.

If the hub refuses to start because the token is weak (under 32 characters), run `python scripts/setup.py --force`. That makes a new token. You then have to pair second devices again.

"The hub refused this window's origin" means the app opened from an unexpected address. Run `npm run doctor`.

## "The hub is running, but Ollama isn't"

```bash
ollama serve
```

If Ollama is installed as the tray app, start it from the Start menu instead. Confirm with `ollama ps`.

## Ollama is stuck (wedged)

Symptoms: a reply never arrives, then IRIS says "Ollama stopped responding ... restart it", or a model swap hangs while the loaded model keeps answering. This is a known Ollama problem triggered by loading a second large model, such as the screenshot model, while another is loaded. IRIS avoids the trigger, notices fast and says so. By default it also tries to restart a stuck Ollama on this PC (see below). To restart it yourself, in PowerShell:

```powershell
Stop-Process -Name 'ollama app','ollama' -Force
Start-Process "$env:LOCALAPPDATA\Programs\Ollama\ollama app.exe"
ollama serve        # only if http://localhost:11434 still does not answer
ollama ps
```

Then run `npm run doctor`. The "Ollama responsiveness" line should say PASS with a live one-token test.

Automatic restart is **on by default** (hub setting `ollama_auto_restart`; turn it off if you want to manage Ollama yourself). It applies only to an Ollama on this PC, waits for a reply in progress to finish, leaves at least 10 minutes between restart episodes and makes at most 3 restart attempts in 24 hours (default). It stops only an `ollama serve` that the hub itself launched, or else the process listening on the configured Ollama port after checking that it is Ollama. To keep evidence of a wedge, start Ollama so its output is logged: `ollama serve >> "$env:LOCALAPPDATA\IRIS\logs\ollama.log" 2>&1`.

If the hub itself is stuck, restart it. Stop with `python packaging/hubctl.py stop` and start with `start`, or use the tray menu. `stop` only ends the process IRIS recorded.

More: [OLLAMA-RELIABILITY.md](OLLAMA-RELIABILITY.md).

## A model is missing

Banner: "A language model is missing", or a doctor line "Model: agent: ... not installed".

```bash
ollama pull gpt-oss:20b
ollama pull qwen3:4b-instruct
ollama pull gemma4:12b
```

`python scripts/setup.py` offers to pull them. With the installer, `python packaging/hubctl.py models` lists them with sizes, and `pull <model> --yes` downloads one. If a fallback model is in use, the banner says "Using ... for the ... role". Replies still work, only differently.

Check free disk space first. The big model is about 13 GB.

## Replies are slow

- A first reply after idle can take several seconds while the model loads.
- On a 16 GB card, switching between the two big models takes about 20 seconds. This is normal.
- If the doctor shows "Model co-residency" as WARN, your GPU is too small to hold the role models together. Close other programs that use GPU memory, such as games and browsers with many tabs.
- With a GPU under 16 GB or none, IRIS works but slowly.

## The screenshot ("look") tool is slow or fails

It needs the vision model. IRIS unloads the other model, loads the vision model (about 20 seconds), then restores the other one. If it says "agent busy, try again", wait for the current task to finish and ask again.

## "Replies are text only"

The hub sent no audio. Its voice model is probably missing. IRIS works fine without it. Run `npm run doctor` to see which voice model is absent.

## Microphone and wake word

Voice is a separate program: `python clients/laptop/main.py --voice`. The Electron app does not listen.

- **"No wake-word model found"**: the model should be at `voice/models/iris.onnx`. This repository does not include it: copy one you trained, or train one (see [voice/wakeword.md](voice/wakeword.md)). The pipeline refuses to start without it and has no fallback.
- **Wrong or no microphone**: check the mic level and noise with `python voice/calibrate.py` (about 10 seconds). It suggests a wake threshold. Use `--device N` to pick another input.
- **Does not wake**: lower `wake_word_threshold` in `voice/config.json`. Watch live scores with `python voice/training/test_wake_word.py`.
- **Wakes by accident**: raise `wake_word_threshold`. The template's 0.5 suits a model trained on your own voice. The notes in [voice/wakeword.md](voice/wakeword.md) recommend 0.8 for the synthetic-voice baseline.
- **Cuts you off mid-sentence**: the default pause cutoff is 600 ms, so a longer pause splits your request.
- **Nothing is spoken back**: see "Replies are text only".
- **A spoken request says "That needs your approval on screen"**: that is intended. Approve on the card. Approvals are never given by voice.
- Real-room accuracy and speaker echo are not yet fully tested. Treat results as approximate.

## A connection expired or stopped working

The Connections screen shows the state of each service.

- **"Google needs you to sign in again"**: run `python scripts/google_connect_smoke.py --connect`. Google apps left in Testing mode expire every 7 days. About 20 seconds, no restart needed.
- **Microsoft "needs you to sign in again"**: the sign-in expired or was revoked (password change, 90 days inactive, admin action). Open Connections, then Reconnect.
- **Blocked by local-only mode**: turn local-only mode off on the Connections screen.
- **"Access blocked: IRIS has not completed the Google verification process"**: add your account as a test user in the Google console.
- **Rate limiting**: IRIS waits and retries. Try again in a minute.
- **GitHub shows not connected**: install the `gh` tool and run `gh auth status`.

Details and the full error tables: [CONNECT-ACCOUNTS.md](CONNECT-ACCOUNTS.md).

## Safe mode: "IRIS is in safe mode"

The hub crashed repeatedly, so the supervisor restarted it with the proactive engine and MCP servers off. You can still chat. The banner shows the reason and the last error line.

1. Read the reason in the banner, then `%LOCALAPPDATA%\IRIS\logs\hub.log` (or `python -m hub log --follow`).
2. Run `npm run doctor` and fix any FAIL.
3. If an update caused it, roll back: `python packaging/hubctl.py rollback --list` shows the saved snapshot, `rollback` restores it.
4. A safe-mode run that stays up for a full window returns to normal mode by itself.

If you started safe mode by hand with `IRIS_SAFE_MODE=1`, remove that variable and restart the hub.

## "Version mismatch"

The app and hub are different versions. Update the older side: install the newer app, or update the hub bundle.

## Something went wrong and I want to see what

- The log view in the Command Center shows each conversation, the tools IRIS called and errors. With the owner sign-in it is under **Advanced**, **Models & access**, the **Activity** tab; you can also press Ctrl+K and type Log.
- `python -m hub log --follow` tails the log. `python -m hub log --session last` shows the last conversation step by step.
- `python -m hub report` writes a redacted bug-report bundle you can share. It goes in `<data dir>\reports` unless you give `--out`.

Details: [LOGGING.md](LOGGING.md).

## IRIS did something I did not expect

- In the Command Center open **Memory**, then the **Privacy** tab, to see what left your machine and what is stored.
- Pause autonomous work: `python -m hub autonomy pause` (resume with `resume`).
- Turn on quiet mode (the moon button) to hold back suggestions.
- Not every action asks, and some unattended work runs without a card; [IRIS-OVERVIEW.md](IRIS-OVERVIEW.md), section 5, says which. If something ran that should have asked, report it with `python -m hub report`.

## Still stuck

Run `npm run doctor`, then `python -m hub report`, and keep both outputs.
