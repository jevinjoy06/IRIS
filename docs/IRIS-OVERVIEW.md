# IRIS overview

This page covers what IRIS is, how the parts fit, how to install, run and pair it, how the safety model works, and what is
not finished. Each section points to the page that holds the detail. For a map of the code itself, see [ARCHITECTURE-MAP.md](ARCHITECTURE-MAP.md).

## 1. What IRIS is

IRIS is a voice-first, proactive assistant that runs on your own machines. A **hub** on a GPU PC plans and carries out tasks with
local language models served by Ollama, keeps its memory in a local SQLite database, and can act on your devices. You talk or
type to a small floating orb. IRIS can also speak up on its own (a meeting coming up, a low battery). It asks before calls its
rules class as risky; [section 5](#5-the-safety-model-in-plain-words) says which calls run without asking.

These design commitments show up throughout the code:

- Language models, speech-to-text and speech synthesis run on your own hardware. No cloud language model is used.
- Network use is explicit. Web search and fetch, weather, and the accounts you connect (Google, Microsoft, GitHub, Canvas, feeds)
  do send requests over the network. Local-only mode blocks the tools classified as network tools. See [PRIVACY.md](PRIVACY.md).
- Only the hub does the reasoning. Clients show state and carry out approved actions.
- Every tool has to be classified. Once outside text is involved fewer calls run freely, and work nobody is watching goes through
  a separate decision that allows, asks or refuses.
- The hardware is a side project. An FPGA wake-word accelerator lives in `hardware/`. The software wake word is the working detector.

## 2. The parts

```mermaid
flowchart TB
  subgraph PC["GPU PC: the hub (port 7865)"]
    API["FastAPI + WebSocket"]
    Brain["Turn loop and agent runner"]
    Tools["Tool registry, router, risk gate"]
    Store[("SQLite memory")]
    Models["Ollama models"]
    API --> Brain --> Tools
    Brain --> Store
    Brain --> Models
  end
  App["IRIS app (orb, text, Command Center)"] <-->|/ws| API
  Agent["Device agent: runs approved actions"] <-->|/ws/agent| API
  Voice["Voice pipeline: wake word, VAD, speech-to-text, speech"] --> API
```

| Part | Where | What it does |
| --- | --- | --- |
| Hub | `hub/` | FastAPI app and WebSocket server (`hub/server.py`): turn loop, agent, tools, memory, autonomy, connectors, pairing, REST API. Entry: `python -m hub`. |
| Models | `hub/models.py`, `hub/models.json` | Role router over Ollama. Roles `fast` (triage and chat), `agent` (plans and uses tools) and `vision`, each with a fallback model. Environment variables `IRIS_MODEL_<ROLE>` override. |
| Turn loop | `hub/brain.py`, `hub/agent/` | The fast model sorts a message into reply or task. A reply streams straight back. A task runs the plan, act, observe loop in `hub/agent/runner.py` with step and time budgets, and can be interrupted. |
| Tools | `hub/tools/` | The registry holds 383 tool definitions: 326 built in and 57 from connectors. Which ones are available depends on connected accounts and settings. |
| Tool router | `hub/tools/router.py` | Offers the model a short, relevant list per request (at most 30 before the task asks for more). See [TOOL-ROUTER.md](TOOL-ROUTER.md). |
| Memory | `hub/memory.py`, `hub/semantic/`, `hub/personal/` | SQLite: conversations, facts, learned procedures, activity, schedules; optional local embeddings; a personal model that is off by default. |
| Autonomy | `hub/autonomy/`, `hub/agent/risk.py` | Approval cards, standing grants, budgets, circuit breaker, quarantine, kill switch, plans you approve before they run. |
| Proactive | `hub/proactive/` | Sensors, routines and a policy engine decide when IRIS speaks up. See [PROACTIVITY.md](PROACTIVITY.md). |
| Connectors | `hub/connectors/` | Google, Microsoft 365, GitHub, Canvas, feeds, notes folder, city data, weather. See [CONNECTORS.md](CONNECTORS.md). |
| MCP and skills | `hub/mcp/`, `hub/skills/` | Third-party MCP servers and owner-written declarative skills. See [MCP.md](MCP.md). |
| Auth and pairing | `hub/auth.py`, `hub/oauth/` | Per-device OAuth grants, pairing by code with a six-word check, and a shared token. See [AUTH.md](AUTH.md). |
| App | `clients/laptop/` | Electron and React interface, a Python text and voice client (`main.py`), and the device agent (`agent.py`). |
| Hub dashboard | `clients/hub-dashboard/` | Admin and monitoring app for the hub PC. |
| Voice | `voice/` | openWakeWord, then voice activity detection, Moonshine transcription, the hub, and Kokoro speech. |
| Hardware | `hardware/` | Verilog wake-word accelerator, testbenches, constraints, ML training scripts, PCB sources. |

## 3. Tools, in numbers

`python scripts/tools_inventory.py --summary` reads the live registry.

| Cut | Count |
| --- | --- |
| Total tool definitions | 383 |
| Built-in policy: read-only / no free path under taint / free under light taint / depends on arguments / model declares risk | 175 / 113 / 19 / 13 / 6 |
| Connector tools: automatic (reads) / ask / never | 34 / 22 / 1 |
| Network class: local / cloud / opens something on the network | 257 / 123 / 3 |

`tests/fixtures/tool_inventory_golden.json` is the reviewed snapshot of every classification. [TOOLS.md](TOOLS.md) is the generated
table for the built-in, Google, city, Canvas and weather tools; connector pages under [connectors/](connectors/github.md) cover the rest.

## 4. Install, run, pair

Windows 11 is the tested system. You need Python 3.13, Node.js 22.12 or newer and Ollama. The default models were chosen for a
GPU with 16 GB of memory.

```bash
python scripts/setup.py --dry-run   # shows what setup would do and changes nothing
python scripts/setup.py             # token, configs, dependencies, model downloads (asks first), health check
npm run hub                         # starts Ollama and the hub; leave it running
npm run client                      # opens the app
npm run doctor                      # health check with a fix for each problem
```

Details: [START-HERE.md](START-HERE.md), [PACKAGING.md](PACKAGING.md), [TROUBLESHOOTING.md](TROUBLESHOOTING.md).

**Pairing a second device.** The hub shows an 8-letter code (single use, 5 minutes, only while the dialog is open) and six words.
On the new device you enter the hub address and the code and check that the same six words appear. A wrong code adds a delay
and never causes a lockout. The device receives its own revocable grant (a 15-minute access token and a rotating 30-day
refresh token). A pairing code can never create an administrator. Replaying an old refresh token revokes the grant. Protocol: [AUTH.md](AUTH.md).

**Connecting accounts.** Connectors are off until you connect them, state what data leaves the PC, and keep credentials in the
Windows Credential Manager or a DPAPI-encrypted file. See [CONNECT-ACCOUNTS.md](CONNECT-ACCOUNTS.md).

## 5. The safety model in plain words

Not every action raises an approval card. What happens to a call depends on the call itself, on whether you are watching, and on
whether text from outside is in the conversation. The rules are code, mainly `hub/agent/risk.py`, `hub/agent/shellclass.py`,
`hub/agent/taint.py` and `hub/autonomy/gate.py`. When a card is needed and nobody can answer, or nobody answers in time, the call
does not run (background goals can instead park the request until you answer).

### A request you typed, with no outside text

The model labels each shell command with a risk (none, destructive, outbound or spend), and can label Python snippets and a few
other calls the same way. Code can raise a label and never lowers it. Risky classes of shell command ask whatever the model calls
them (`hub/agent/shellrisk.py`). The checks read the text of the command, so a harmful command that the model labels harmless and
that no check recognises runs without a card.

| Asks first | Runs without a card |
| --- | --- |
| A shell command labelled risky, or with no label at all | A shell command labelled harmless that matches no check. Examples: running a script or program by name (a build or test run may delete or install things), `move`, `ren`, `Copy-Item -Force`, `Set-Content`, appending with `>>`, `git pull`, reading a web page with a plain `curl` |
| Whatever the label: deleting files or data, discarding git work (`reset --hard`, `clean -f`, `restore`, `stash drop`, `branch -D`), shutting down, restarting or logging off, stopping programs or services, formatting or partitioning disks, deleting registry keys, scheduled tasks or accounts, installing or removing software and packages, downloading a file or downloading and running something, and commands that cannot be read (encoded or built while running) | |
| Other matches, for example a `>` overwrite, sending or uploading (`curl -d`, `git push`, mail commands), payment services, reading secret files or environment variables, calling the hub's own API | |
| Python labelled risky, or that deletes, moves or kills, sends data, asks for network access or an extra writable folder, or builds file paths while it runs (unless the `exec` autonomy level is at its highest) | Other Python snippets, run in a restricted child process that is not a security boundary (see below) |
| Overwriting a non-empty file with the file tool | Creating a new file inside the file sandbox (your home folder by default; credential and startup locations are refused) |
| With the file tools: deleting a file; moving, copying, renaming, unpacking or creating documents outside the scratch folder | Reading, listing and searching files |
| Opening an app that is not on the well-known list, or a `mailto:` link; stopping a program, sleep, locking the screen, closing a window | Opening a well-known app; minimizing, maximizing or restoring a window; volume and media controls |
| Opening a link in your browser, unless it is a plain https address (no query part) on a site you named or a search returned; a raw HTTP request or web watch for any other site; an HTTP request that sends data | Searching the web, and fetching or browsing any public page |
| Changes to connected accounts (mail, calendar, tasks, drive, GitHub); MCP tools you have not marked read-only; forged tools; a new or changed scene | Most reads from connected accounts; adding to a notes folder you allowed; saving or forgetting memories; clipboard text; timers, alarms and schedules |

Some developer and device tools decide from their arguments; [TOOLS.md](TOOLS.md) lists the built-in tools and when they ask. Your
own guard rules can add a card or refuse a call, and a plan you approve covers the exact calls it lists.

**The `run_python` sandbox is not a security boundary.** The restricted process refuses ordinary attempts to use the network,
start programs, write outside its scratch folder (or a folder you approved) and read protected secret files such as `.env` and
key files. It can read other files, and code written to get around these refusals can. Most snippets run without a card, so treat
one like any program run under your account. The shell checks above are not a sandbox either.

### After outside text has entered the conversation

Web pages, mail, calendar entries and files can contain instructions aimed at an assistant. A result that carries such text taints
the task and, for a few minutes or longer, the session (`hub/agent/taint.py`). A call that asks in the table above still asks.

- **Light taint** (web results, clipboard contents, file, window and process names, ordinary files IRIS did not write, requests made by voice): read-only tools
  stay free, and so does a short list of low-impact calls, for example notifications, timers, focusing a window, media keys, small
  volume changes, opening a well-known app, writing in the scratch folder, a shell command that passes a strict read-only check,
  and fetching only an address you typed, a search returned, or the front page of a site already named. Everything else asks,
  including all other shell commands and all Python. "Allow for this task" is offered only here, for the exact same call.
- **Strict taint** (mail, calendar and other private account data, Office and PDF documents, files in download or inbox folders,
  MCP servers by default, live video, unknown sources): only read-only tools run without a card. These include web search, which
  sends the query out.
- A narrow exemption covers a few calls whose entire content you typed yourself (`hub/agent/ownerquote.py`).
- In a turn you are watching, the output of a shell command or Python snippet is not marked as outside text, even if it came from
  the network.

### Work nobody is watching

Scheduled tasks, goals, triggers and actions IRIS starts itself go through `hub/autonomy/gate.py`.

- Deleting, sending, spending, network use from the shell or Python, and anything touching IRIS's own secrets and state need your
  approval each time. Home security actions and changes to IRIS's own limits are refused. While autonomy is paused, nothing runs.
- Other calls follow a level per area. With the default levels, reading (including read-only shell commands), notifications and
  timers, web fetching and browsing, and writing in the scratch folder run without a card. Desktop actions, your files, other
  shell commands and Python, and memory changes ask. Creating schedules, alarms and routines is refused.
- You can raise an area that is not risky to act and report, or give a standing grant. Daily budgets apply.
- Taint rules apply first. In these runs, output from tools outside a small internal list counts as outside text.
- A proactive suggestion that you accept runs with only read-only tools and notifications free, apart from the taint rules.
  The older `allow_autonomous_exec` setting, off by default, loosens this.

### Other controls

1. **You can pause everything.** `python -m hub kill` pauses autonomy, proactive features, connectors and the tool forge without
   stopping the hub; `--resume` restores what was on.
2. **Learned preferences never loosen rules.** The personal model cannot change risk, approvals, budgets or taint.
3. **The hub is locked down by default.** A hub with no token answers only the local machine, a token shorter than 32 characters
   refuses to start, browser origins are allow-listed, and IRIS's own web tools may not call the hub.

These controls reduce risk. They do not make a language model trustworthy, and the project has had no independent security audit.
Read the card before you approve it.

## 6. Status and known limits

- This is a personal project with one main test machine (Windows 11, NVIDIA GPU). Other platforms are untested.
- The `run_python` sandbox is not a security boundary (section 5).
- Tool Forge (the assistant drafting new tools) is off by default and dry-run only. Its sandbox is not an operating-system
  security boundary.
- Small local models make mistakes. They can stall on vague requests, pick the wrong tool, or need a second try.
- A 16 GB GPU cannot keep the large agent model and the small fast model loaded together, so switching costs time.
- The hub speaks plain HTTP and WebSocket. Use it on the local machine or over a private network such as Tailscale.
- No wake-word model ships; you train or supply one ([voice/wakeword.md](voice/wakeword.md)).
- The installer is unsigned.

## 7. Hardware

| Piece | State |
| --- | --- |
| RTL: MAC unit, systolic array, sequential 40-64-2 network, wake gate, I2S receiver, audio front end, UART wake byte | Simulated with Icarus Verilog. Resource figures are Yosys estimates, not Vivado results. |
| Trained weights | For the stand-in word "marvin" from Speech Commands, not "IRIS". |
| Board targets | Current: RealDigital Blackboard (Zynq XC7Z007S, programmable logic only). Original and fallback: Basys 3 (Artix-7 XC7A35T). Simulation only for both: **nothing has been run on a board**, and the Blackboard Pmod pin order is unverified. |
| Microphone PCB | Routed; the KiCad design-rule check reports no violations, with some library, courtyard and track checks set to ignore. Not fabricated. |
| Vivado timing | Not run. |

Design notes: [../hardware/docs/architecture.md](../hardware/docs/architecture.md),
[../hardware/docs/bringup.md](../hardware/docs/bringup.md),
[../hardware/docs/bringup-blackboard.md](../hardware/docs/bringup-blackboard.md).
