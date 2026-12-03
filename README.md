# IRIS

A voice-first assistant that runs on your own machines: local language models, 383 tools behind approval gates, a desktop
app, and a side project that moves the wake word into FPGA logic (simulation only).

<p align="center">
  <a href="docs/media/iris-hype.mp4"><img src="docs/media/iris-hype.gif" alt="IRIS demo animation: the voice orb and a task that fails and recovers" width="800"></a><br>
  <a href="docs/media/iris-hype.mp4">Full video (49 s, silent)</a>
</p>

**All rights reserved.** There is no licence file. You are welcome to read the code and open issues; copying, modifying or
redistributing it is not permitted. Dependencies keep their own licences: [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md).

[![public-ci](https://github.com/jevinjoy06/IRIS/actions/workflows/public-ci.yml/badge.svg)](https://github.com/jevinjoy06/IRIS/actions/workflows/public-ci.yml)

## In two minutes

IRIS is a personal assistant made of a hub and its clients. The hub runs on a PC with a GPU. It plans multi-step tasks
with language models served by Ollama, keeps its memory in SQLite, and acts through tools. Calls classed as deleting, sending or
spending stop at an approval card, and text from web pages, files and mail is treated as untrusted. Not every action asks: see
[what runs without a card](docs/IRIS-OVERVIEW.md#5-the-safety-model-in-plain-words). The clients are a desktop app
(an orb you talk or type to), a command-line voice client and a device agent, and each is paired with its own revocable
credential. The hardware side of the project implements a small wake-word network in Verilog.

| An approval before anything is sent | Every step of a task, including the failure |
| --- | --- |
| <img src="docs/images/app-approval.png" alt="Approval card showing recipient, subject and attachment" width="360"> | <img src="docs/images/app-tasks.png" alt="Task view with a failed search followed by a recovery" width="480"> |

<details>
<summary>More screenshots: connected accounts and the phone layout</summary>

<img src="docs/images/app-connections.png" alt="Connections view showing what data each account sends" width="640">
<img src="docs/images/phone-needs-you.png" alt="Phone layout with approvals waiting, one from an untrusted source" width="260">
</details>

Screenshots come from the web build against a scripted mock hub with invented data.

| At a glance | | Check it with |
| --- | --- | --- |
| Tools | 383 definitions: 326 built in, 57 from connectors | `python scripts/tools_inventory.py --summary` |
| Python tests | 6,860 passed, 27 skipped, from 213 test files | `python -m pytest -q -n auto` |
| App tests | 905 passed, 1 skipped, from 98 test files | `cd clients/laptop && npm ci && npm test` |
| Verilog | 16 testbenches: all passed with the full stimulus set; 14 run from this repository as is | `bash hardware/sim/run_all.sh` |
| FPGA size (Yosys estimate) | Blackboard (XC7Z007S): 4,729 LUTs; Basys 3 (XC7A35T): 4,704; both 9 DSP48E1, 5 RAMB18 | `bash hardware/sim/synth_check.sh blackboard`, then without the argument |

Figures were measured on 2026-11-26 on Windows 11 with Python 3.13 and Node 24, on the files in this repository (the Python
and app tests again on 2026-12-01).

## Architecture

```mermaid
flowchart LR
  subgraph Clients["Clients"]
    App["Desktop app: orb and Command Center"]
    Voice["Voice: wake word, VAD, speech-to-text"]
    Agent["Device agent"]
    FPGA["FPGA wake word (simulation only)"]
  end
  subgraph Hub["Hub on the GPU PC"]
    API["FastAPI + WebSocket"]
    Loop["Triage and task runner"]
    Router["Tool router"]
    Gate["Risk, taint and autonomy gates"]
    Tools["Tool registry"]
    DB[("SQLite")]
    LLM["Ollama models"]
  end
  FPGA -. "UART byte" .-> Voice
  Voice --> API
  App <--> API
  API --> Loop --> Router
  Loop --> LLM
  Loop --> Gate --> Tools
  Tools --> DB
  Tools <--> Agent
  Tools -.-> Net["Web and connected accounts"]
```

More: [overview](docs/IRIS-OVERVIEW.md), [design and trade-offs](docs/DESIGN.md), [decision records](docs/DECISIONS.md).

### Code maps

[![Module map of the code](docs/graph/overview.svg)](docs/ARCHITECTURE-MAP.md)

[Architecture map](docs/ARCHITECTURE-MAP.md): request path and module diagrams, the most connected files, and the
[graph data](docs/graph/graph-summary.json) behind them.

## In fifteen minutes: where to look

**The hub and the agent loop.** [`hub/server.py`](hub/server.py) is the entry point and [`hub/brain.py`](hub/brain.py) handles a
turn. A small model [triages](hub/agent/triage.py) each message. Tasks go to the [task runner](hub/agent/runner.py), which
has step and time budgets, feeds failures back to the model and can be interrupted. [`hub/models.py`](hub/models.py) maps roles
to local models with fallbacks and keeps the large one loaded.

**Tool catalog and router.** 383 tool definitions do not fit a 16k-token model window, so a deterministic
[router](hub/tools/router.py) offers a short list per request and a `find_tools` call fetches more. Being offered a tool
does not give the model permission to use it. [How it works](docs/TOOL-ROUTER.md), [tests](tests/test_router.py).

**Safety gates.** In the [risk gate](hub/agent/risk.py), code can raise a model's risk label but never lower it, and the gate
refuses when there is nobody to ask. [Taint tracking](hub/agent/taint.py) tightens the rules after third-party text arrives.
Unattended work goes through a [pure decision function](hub/autonomy/gate.py) that is [property-tested](tests/test_autonomy_gate.py). Every tool must
be classified or [a test fails](tests/test_tool_policy.py). There is also an [injection test corpus](tests/sim/injection_corpus.yaml).

**Pairing and OAuth.** An [OAuth device flow](hub/oauth/service.py) with rotating refresh tokens and reuse detection;
[pairing](hub/oauth/pair.py) with a single-use 8-letter code and [six words](hub/safety_words.py) derived from the hub key and the
code; [proof of possession](hub/oauth/pop.py) for the phone web app. [Protocol and threat model](docs/AUTH.md),
[tests](tests/test_pair_code.py).

**Voice.** [Wake word, VAD, transcription and speech](voice/pipeline.py), [barge-in](voice/bargein.py),
[end-of-utterance hints](voice/endpoint.py). No wake-word model ships: [train or supply one](docs/voice/wakeword.md).

**FPGA and PCB.** A 40-64-2 network runs on [one multiply-accumulate unit](hardware/rtl/nn_seq.v) (a parallel version would
need 2,688 multipliers; each board's chip has fewer than 100 DSP slices). Alongside it are a
[fixed-point audio front end](hardware/rtl/audio_fe.v) matched bit for bit against a [Python model](hardware/ml/frontend.py), an
[I2S receiver](hardware/rtl/i2s_rx.v), a [wake gate](hardware/rtl/wake_gate.v) and [testbenches](hardware/tb). There are
constraints for the current target, the [Blackboard](hardware/constraints/blackboard.xdc) (Zynq-7007S), and for the original
[Basys 3](hardware/constraints/basys3.xdc), which is kept as a fallback. There is also a
[microphone PCB](hardware/pcb/iris_mic_pmod) with Gerbers.
[Design notes and measurements](hardware/docs/architecture.md).

**Tests.** [`tests/`](tests) covers the hub with a [fake Ollama](tests/fake_ollama.py), needs no GPU, model or account, and
includes a [simulation harness](tests/sim). The app's tests are in [`clients/laptop/test`](clients/laptop/test).

| Folder | Contents |
| --- | --- |
| [`hub/`](hub) | Server, agent, tools, memory, autonomy, connectors, pairing |
| [`clients/`](clients) | Desktop app (Electron and React), command-line client, device agent, hub dashboard |
| [`voice/`](voice) | Voice pipeline and wake-word training |
| [`hardware/`](hardware) | Verilog, testbenches, constraints, ML scripts, PCB |
| [`packaging/`](packaging), [`scripts/`](scripts) | Installer pieces, setup, tools |

## Status and limits

This is a personal project in active development, tested mainly on one Windows 11 PC with an NVIDIA GPU.

- The hub, the desktop app, tools with approval cards, memory, proactive notices and device pairing are implemented and covered by tests.
- The Google, Microsoft and Canvas connectors are covered by tests against fake services; this repository shows no test against real accounts of those three.
- The safety gates reduce risk. They do not make a language model trustworthy, and there has been **no third-party security audit**.
- Small local models stall or pick the wrong tool at times.
- **Hardware: simulation and Yosys estimates only, for both targets (Blackboard, and Basys 3 as the fallback). Nothing has
  been run on a board.** Vivado has not been run, so timing is unchecked. The Blackboard's Pmod pin order is unverified. The PCB is not fabricated (KiCad's design-rule check reports
  no violations, with some library, courtyard and track checks set to ignore).
- **Wake word in hardware:** trained on the stand-in word "marvin". On held-out Speech Commands audio it detects 57 % of
  utterances (3 s stream, clean) with 0.9 false wakes per hour of isolated-word speech, 4.9 with noise. That is weaker than the
  software detector and is not a real-room measurement. Source: [`eval_after.json`](hardware/ml/eval_after.json).
- Only Windows has been tested, the installer is unsigned, and the hub uses plain HTTP (use localhost or a private network such as Tailscale).

## Quick start

Steps 1 and 2 need no GPU, model or account. All commands are for Windows 11.

### 1. Look at the app (Git and Node.js 22.12 or newer)

```bash
git clone https://github.com/jevinjoy06/IRIS.git
cd IRIS/clients/laptop
npm ci
npm run mock       # scripted hub on port 7865
npx vite           # in a second terminal, then open http://localhost:5173
```

Type anything, and the mock plays a task that fails, recovers and asks for approval. If port 7865 or 5173 is taken (for
example by a hub you already run), stop that program first.

### 2. Real hub, fake model (Python 3.13, no GPU)

Run these from the repository folder (`cd ../..` if you are still in `clients/laptop`). A virtual environment keeps the
packages out of your system Python: `py -3.13 -m venv .venv`, then `.venv\Scripts\activate` in each terminal.

```bash
pip install -r hub/requirements.txt
python scripts/fake_ollama_server.py --port 11535      # terminal 1
```

```powershell
# terminal 2 (PowerShell)
$env:OLLAMA_BASE_URL = "http://127.0.0.1:11535/v1"
$env:IRIS_NO_BOOTSTRAP = "1"      # no token: the hub then accepts this machine only
python -m hub
```

Then start the app against this hub: in `clients/laptop`, run `npm ci` (skip it if you did step 1) and `npx vite` (with the
mock hub stopped) and open
http://localhost:5173. Type `tool:execute_command {"command":"del no-such-file.txt"}`: the fake model requests the command and
the real approval gate stops it with a card. Press **Deny** and nothing runs.

### 3. Full install (Windows 11, Ollama, a 16 GB GPU recommended)

You need [Python 3.13](https://www.python.org/downloads/), [Node.js 22.12 or newer](https://nodejs.org),
[Ollama](https://ollama.com/download) and about 25 GB of free disk for the models (`qwen3:4b-instruct` 2.5 GB,
`gpt-oss:20b` 13 GB, `gemma4:12b` 8 GB). From the repository folder:

```bash
python scripts/setup.py --dry-run   # shows what setup would do and changes nothing
python scripts/setup.py             # token, configs, dependencies, model downloads (asks first), health check
npm run hub                         # starts Ollama and the hub; leave it running
npm run client                      # in a second terminal: opens the app (the first time it downloads Electron)
```

Without a terminal prompt (or if you answer No), setup downloads no model and prints the `ollama pull` commands. Voice is
optional and separate: no wake-word model ships, and the hub and the app work without it.

Walkthrough: [docs/START-HERE.md](docs/START-HERE.md). Problems: [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md).

### Tests and hardware simulation

```bash
pip install -r hub/requirements.txt pytest pytest-asyncio pytest-xdist pytest-rerunfailures httpx hypothesis numpy scipy pillow
python -m pytest -q -n auto

# Icarus Verilog needed (for example from OSS CAD Suite, unpacked to ~/tools/oss/oss-cad-suite, or set IVERILOG_BIN).
# On Windows run this in Git Bash.
python hardware/ml/gen_fe_vectors.py     # needs numpy; makes the audio stimulus that is not published
bash hardware/sim/run_all.sh
```

All 16 benches passed on 2026-11-26 with the full stimulus. Two use audio samples cut from the Speech Commands dataset, which
are not published: `gen_fe_vectors.py` writes synthetic stimulus for `tb_audio_fe` (15 of 16 then pass), and `tb_basys3_mic`
needs the dataset and `hardware/ml/gen_system_vectors.py`.

## Contributing and security

[CONTRIBUTING.md](CONTRIBUTING.md) is short. To report a vulnerability, read [SECURITY.md](SECURITY.md) first.
