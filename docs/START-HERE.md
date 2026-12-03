# Start here

This page gets IRIS running on a Windows PC and shows you what to try first. You do not need to be a developer, but you will type a few commands.

Things marked **planned** are not built yet.

## What IRIS is

IRIS is an assistant you talk to or type to. It runs on your own computer. The thinking is done by language models running locally through Ollama, so your conversations are not sent to a cloud model.

- A **hub** runs on a PC with a good graphics card. It holds the models and your memory.
- An **app** shows a small floating orb. You type or speak to it. The app can run on the hub PC or on a second device.
- IRIS can look things up, work with your files, set timers and alarms, and, if you connect them, read your calendar and mail.
- It asks before actions its rules class as risky. Not every action asks; see [Confirmation cards](#confirmation-cards).

## What you need

| Need | Notes |
| --- | --- |
| Windows 11 | Other systems are untested. |
| Python 3.13, Node.js 22.12 or newer, Git | From source only; the installer brings its own Python. From python.org, nodejs.org and git-scm.com. |
| A PC with an NVIDIA GPU, 16 GB VRAM | For the default models. A smaller GPU or no GPU still works, but slowly. |
| About 25 GB of free disk | For the models. Allow another 1 to 2 GB for the code and its packages. |
| Ollama | Free, from ollama.com. IRIS never installs it silently. |
| Tailscale | Only if you want a second device. Free, from tailscale.com. |
| A Google or Microsoft account | Optional. Only for calendar and mail. See [CONNECT-ACCOUNTS.md](CONNECT-ACCOUNTS.md). |

The default models are `qwen3:4b-instruct` (about 2.5 GB), `gpt-oss:20b` (about 13 GB) and `gemma4:12b` for reading screenshots (about 8 GB). The list is in `hub/models.json`. On a 16 GB card the two big models cannot sit in memory together, so a switch between them can take about 20 seconds.

## Install

Pick one.

### Option A: the installer

The installer is `IRIS-Setup-<version>.exe`. You build it from the source with `npm run package` (details in [PACKAGING.md](PACKAGING.md)). A public download page is **planned**; none is published yet. The installer is unsigned, so Windows SmartScreen shows "Windows protected your PC". Choose **More info**, then **Run anyway**.

It installs for your user account and does not need admin rights. On first run the app asks one question:

- **This PC runs the IRIS hub.** The app sets up a private Python runtime, offers to install Ollama (it opens ollama.com/download and does not install it for you), lists the models with their sizes, and downloads them only after you confirm. It then starts the hub and manages it from the tray icon.
- **Connect to my hub.** Use this on a second device. You pick or type the hub address, enter the pairing code from the hub PC and check the six words (see [Add a second device](#add-a-second-device)).

### Option B: from source

You need Python 3.13 (python.org), Node.js 22.12 or newer (nodejs.org) and Ollama. Download the source and open a terminal
in the IRIS folder:

```bash
git clone https://github.com/jevinjoy06/IRIS.git
cd IRIS
```

Then run:

```bash
python scripts/setup.py     # token, configs, models, dependencies, then a health check
npm run hub                 # starts Ollama and the hub; leave this window open
npm run client              # opens the IRIS app
```

`npm run all` starts the hub and the app together.

`setup.py` asks before it downloads anything large. Add `--yes` to accept everything, or `--dry-run` to see what it would do without changing anything. It is safe to run again. If `python` is not found, use `py -3.13 scripts/setup.py`.

`npm run client` goes in a second terminal. The first time, it downloads Electron (the app's runtime, a bit over 100 MB). On a PC where `setup.py` set up the hub, the app opens already connected to that hub; the installer's first-run questions do not appear.

If `npm run hub` says the port is busy, another hub or program owns port 7865: stop it, or add `HUB_PORT=<number>` to `hub/.env` and start both again.

## First run

1. Start the hub. In the app, the status line should say it is connected. If a banner says it cannot reach the hub, see [TROUBLESHOOTING.md](TROUBLESHOOTING.md).
2. The first model reply can take a while because the model has to load into GPU memory.
3. In the installer, the first-run wizard walks you through: this computer, models, connectors, privacy, about you, and a "Try it" page. Connectors, privacy, about you and "Try it" are optional.
4. Check that everything is healthy:

```bash
npm run doctor
```

Every line is PASS, WARN or FAIL. Each problem comes with the fix.

## What to try first

IRIS has two modes. Press **Ctrl+Space** to switch between them.

- **Ambient** is a small window with the orb, a one-line status and what IRIS is doing. Start typing to talk to it, or press `/`. Press **Esc** to interrupt it.
- **Command Center** is the full view. The sidebar has Today, Ask, Needs you, Tasks, Memory and Connections, a **More** group, and Settings. [UI.md](UI.md) lists every view.

The moon button turns on quiet mode, which holds back suggestions.

Try typing these:

- "How much battery do I have?" (reads the battery)
- "What is eating my CPU?" (lists the busiest programs)
- "Set a timer for 20 minutes."
- "How big is my Downloads folder?"
- "What does the PDF in Downloads say?"
- "Convert 72 F to C." or "What is the date 90 days from today?"
- "Look through my files for my tax notes."
- "Remember that my sister's birthday is June 3."

Once you connect an account: "What is on my calendar today?"

Every tool IRIS can use, and whether it asks first, is listed in [TOOLS.md](TOOLS.md).

### Wake word and voice (optional)

Everything else works without voice. The wake phrase is **"hey iris"**. Speech runs on your machine: the wake word model is `voice/models/iris.onnx` (not included in this repository: copy or train one, see [voice/wakeword.md](voice/wakeword.md)), transcription uses Moonshine and speech uses Kokoro. Voice is not part of the Electron app. It is a separate program:

```bash
pip install -r voice/requirements.txt
pip install --no-deps -r voice/requirements-moonshine.txt
python clients/laptop/main.py --voice
```

The second command is separate because that package's metadata asks for a PyTorch version that does not exist for Python 3.13. Spoken replies also need `kokoro-v1.0.onnx` and `voices-v1.0.bin` in `voice/models/` (about 340 MB, from github.com/thewh1teagle/kokoro-onnx/releases), and the transcription model downloads on first use. If something is missing, voice mode says what and stops; text chat keeps working.

`setup.py` creates `voice/config.json` from the template. `npm run doctor` shows whether the voice models are present. A spoken request that needs approval says "That needs your approval on screen." Approvals are never given by voice.

## Confirmation cards

IRIS asks before calls its rules class as risky. In a request you type yourself, with nothing from outside in the conversation, these ask, among others:

- deleting or overwriting a file with IRIS's file tools
- sending email, replying, inviting people, sharing a file, and other changes to connected accounts such as calendar events and tasks
- stopping a program, closing a window, locking the screen, sleep
- shell commands and scripts that the model marks as risky or that match a safety check (for example deleting files, `git reset --hard`, shutting down, installing software, `git push`, uploads)
- opening an app that is not on the well-known list

Many other things run **without** a card. They include shell commands that are marked harmless and match no check (these can run programs and scripts, or move, rename and overwrite files), most Python snippets (the sandbox they run in is not a security boundary), creating new files, opening well-known apps and reading web pages. The details are in [IRIS-OVERVIEW.md](IRIS-OVERVIEW.md), section 5.

The card shows the exact command or message, the device and the reason. You choose:

- **Allow once** (or `Y`) approves this one action. The button is disabled for a moment and until you have scrolled to the end of long text, so you cannot approve what you have not seen.
- **Allow for this task** (or `T`) approves that same exact action again during the task. It never covers email send, invitations, RSVPs or sharing.
- **Deny** (or `N`, or `Esc`) refuses. A declined task shows "You declined", not a green check.

After IRIS reads outside text (an email, a web page, a file it did not write) it asks about many more things. After mail, calendar entries or documents, only read-only tools run without a card.

Work IRIS does on its own (a scheduled job, a proactive action) follows separate rules. With the default settings it can read, notify you, set timers, fetch web pages and write in its scratch folder without a card. Deleting, sending and spending need your approval, and so do changes to your files, desktop actions and shell commands that are not read-only.

## Add a second device

You need Tailscale on both machines, signed in to the same account.

1. In the app on the hub PC, open Settings, **Devices & access**, turn on **Let my other devices reach IRIS**, then choose **Pair a device**. It shows a code that works once, for a few minutes, and six words.
2. On the other device, install IRIS, choose **Connect to my hub**, type the code and check that the same six words appear. The device gets its own grant, which you can revoke from the same screen.

### Without the app: a pairing file

This older route copies the shared token.

1. On the hub PC, find its Tailscale address with `tailscale ip -4`. Put it in `hub/.env` as `HUB_HOST` and restart the hub. The hub then stops listening on localhost, so point the apps on that PC at the same address. Never use `0.0.0.0`. With the installer the file is `%LOCALAPPDATA%\IRIS\.env`.
2. On the hub PC, run:

```bash
python scripts/pair.py [machine-name]
```

It sends a one-time pairing file (valid 30 minutes) to one of your own Tailscale machines and prints a 6-digit code. It does not print the token.

3. On the other device, with the IRIS source:

```bash
py scripts/setup.py --client-only
npm run laptop
```

`setup.py` takes the file from the Tailscale inbox, asks for the 6-digit code, shows the hub address, writes the configs and deletes the file. `npm run laptop` runs the app and the device agent together. The file sets up the device agent and the command-line client; the app asks for a pairing code of its own the first time (step 2 above). A device that only connects does not need Ollama, models or a GPU.

## Where your data lives

With the installer:

| What | Where |
| --- | --- |
| The app | `%LOCALAPPDATA%\Programs\IRIS` |
| App settings | `%APPDATA%\IRIS\config.json` |
| Hub data: database `iris.db`, `.env`, `models.json`, `backups\`, `logs\`, `runtime\` | `%LOCALAPPDATA%\IRIS` |

From source, the database and settings stay in the repo: `hub/iris.db`, `hub/.env`, `clients/*/config.json` and `voice/config.json`. Logs are in `%LOCALAPPDATA%\IRIS\logs`. Never share or commit `hub/.env`: it holds your token.

Your conversations, memory and activity are in `iris.db` on the hub PC and nowhere else. See [PRIVACY.md](PRIVACY.md).

## Back up and export

- **Automatic backup.** The hub makes one database backup per day when it starts and keeps the newest 7, in the `backups` folder next to `iris.db`.
- **Back up now:** `python -m hub backup`. List them with `python -m hub backup --list`. Restore with `python -m hub backup --restore latest` (the hub must be stopped; the old database is kept as `iris.db.pre-restore`).
- **Export your data:** in the Command Center open **Memory**, then the **Privacy** tab, and choose **Export everything**. You get `iris-export.zip` with one JSON file per table. Settings, connector credentials and sign-in tokens are not included. It needs an owner sign-in, such as the app on the hub PC (see [PRIVACY.md](PRIVACY.md#who-can-read-sensitive-facts)).

## Safe mode

Safe mode starts the hub with the two most failure-prone parts off: the proactive engine and MCP servers. You can still talk to IRIS and see why it was needed. The app shows a banner, "IRIS is in safe mode".

It turns on in two ways:

- The supervisor `python packaging/hubctl.py watch` restarts a crashing hub. After repeated crashes in a short time it restarts it in safe mode. Nothing starts this supervisor for you, so run it yourself if you want it.
- You can start the hub yourself with the environment variable `IRIS_SAFE_MODE=1`.

The banner links to rollback options. `python packaging/hubctl.py rollback --list` shows the saved last-known-good snapshot.

## Pause IRIS acting on its own

Turn on quiet mode (the moon button) to hold back suggestions. To pause autonomous actions from a terminal, run `python -m hub autonomy pause` and `python -m hub autonomy resume` to continue.

## Uninstall

Installer: remove IRIS in Windows Settings, Apps. This stops the hub and removes the "IRIS Hub" logon task. It keeps your data. An interactive uninstall asks whether to delete data too (the default is No). To delete everything by hand, remove `%APPDATA%\IRIS` and `%LOCALAPPDATA%\IRIS`.

From source:

1. If you registered autostart with `python packaging/hubctl.py autostart install`, run `python packaging/hubctl.py autostart remove`.
2. Delete the IRIS folder. That removes `hub/iris.db` and the config files. Copy them first if you want to keep them.
3. Optional: delete `%LOCALAPPDATA%\IRIS` (logs) and remove models with `ollama rm <name>`.

## Next

- Connect your accounts: [CONNECT-ACCOUNTS.md](CONNECT-ACCOUNTS.md)
- What is stored and what leaves your PC: [PRIVACY.md](PRIVACY.md)
- When something breaks: [TROUBLESHOOTING.md](TROUBLESHOOTING.md)
- All docs: [README.md](README.md)
