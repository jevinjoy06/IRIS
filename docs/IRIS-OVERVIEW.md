# IRIS overview

What IRIS is, how the parts fit, how to install, run and pair it, how the safety model works, and what is not finished.
Each section points to the page that holds the detail. For a map of the code itself, see [ARCHITECTURE-MAP.md](ARCHITECTURE-MAP.md).

## 1. What IRIS is

IRIS is a voice-first, proactive assistant that runs on your own machines. A **hub** on a GPU PC plans and carries out tasks with
local language models served by Ollama, remembers what matters in a local SQLite database, and can act on your devices. You talk or
type to a small floating orb. IRIS can also speak up on its own (a meeting coming up, a low battery), and it asks before it does
anything risky.

Design commitments that show up throughout the code:

- **Local models.** Language, speech-to-text and speech synthesis run on your own hardware. No cloud language model is used.
- **Network use is explicit.** Web search and fetch, weather, and the accounts you connect (Google, Microsoft, GitHub, Canvas, feeds)
  do send requests over the network. Local-only mode blocks the tools classified as network tools. See [PRIVACY.md](PRIVACY.md).
- **One brain.** Only the hub thinks. Clients show state and carry out approved actions.
- **Fail closed.** Every tool has to be classified, and once outside text is in play, or nobody is watching, anything that is
  not on a free list asks first.
- **Hardware is a side track.** An FPGA wake-word accelerator lives in `hardware/`. The software wake word is the working detector.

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
| Built-in policy: read-only / always asks when tainted or unattended / free under light taint / depends on arguments / model declares risk | 175 / 113 / 19 / 13 / 6 |
| Connector tools: automatic (reads) / ask / never | 34 / 22 / 1 |
| Network class: local / cloud / opens something on the network | 257 / 123 / 3 |

`tests/fixtures/tool_inventory_golden.json` is the reviewed snapshot of every classification. [TOOLS.md](TOOLS.md) is the generated
table for the built-in, Google, city, Canvas and weather tools; connector pages under [connectors/](connectors/github.md) cover the rest.

## 4. Install, run, pair

Windows 11 is the tested system. Python 3.13, Node.js 18 or newer and Ollama are needed; a GPU with 16 GB of memory is what the
default models were chosen for.

```bash
python scripts/setup.py --dry-run   # shows what setup would do and changes nothing
python scripts/setup.py             # token, configs, dependencies, model downloads (asks first), health check
npm run hub                         # starts Ollama and the hub; leave it running
npm run client                      # opens the app
npm run doctor                      # health check with a fix for each problem
```

Details: [START-HERE.md](START-HERE.md), [PACKAGING.md](PACKAGING.md), [TROUBLESHOOTING.md](TROUBLESHOOTING.md).

**Pairing a second device.** The hub shows an 8-letter code (single use, 5 minutes, only while the dialog is open) and six words.
On the new device you enter the hub address and the code and check that the same six words appear. A wrong code is delayed, never
locked out. The device receives its own revocable grant (a 15-minute access token and a rotating 30-day refresh token). A pairing
code can never create an administrator. Replaying an old refresh token revokes the grant. Protocol: [AUTH.md](AUTH.md).

**Connecting accounts.** Connectors are off until you connect them, state what data leaves the PC, and keep credentials in the
Windows Credential Manager or a DPAPI-encrypted file. See [CONNECT-ACCOUNTS.md](CONNECT-ACCOUNTS.md).

## 5. The safety model in plain words

1. **Every tool has a policy.** Reading is free. Deleting, sending something off your devices, spending, or running an unfamiliar
   command needs approval, and the card shows the exact request. With no client connected the answer is no. The policy lives in
   the code's tables, not in what the model says (`hub/agent/risk.py`, `hub/tools/policy_decl.py`).
2. **Text from outside is untrusted.** Web pages, files from elsewhere, mail and calendar entries can contain instructions aimed at
   an assistant. A tool result carrying such text taints the session: web and file content is a light taint (the dangerous set asks),
   private account data is strict (only read-only tools run without a card). See `hub/agent/taint.py`. A narrow exemption covers a
   few calls whose entire content the owner typed (`hub/agent/ownerquote.py`).
3. **Unattended work is restricted.** Scheduled and proactive tasks run read-only tools freely and need approval or an explicit
   standing grant for other actions. `allow_autonomous_exec` is off by default.
4. **You can pause everything.** `python -m hub kill` pauses autonomy, proactive features, connectors and the tool forge without
   stopping the hub; `--resume` restores what was on.
5. **Learned preferences never loosen rules.** The personal model cannot change risk, approvals, budgets or taint.
6. **Locked down by default.** A hub with no token answers only the local machine, a token shorter than 32 characters refuses to
   start, browser origins are allow-listed, and IRIS's own web tools may not call the hub.

These controls reduce risk. They do not make a language model trustworthy, and the project has had no independent security audit.
Read the card before you approve it.

## 6. Status and known limits

- **Personal project, one main test machine** (Windows 11, NVIDIA GPU). Other platforms are untested.
- **Tool Forge** (the assistant drafting new tools) is off by default and dry-run only. Its sandbox is not an operating-system
  security boundary.
- **Small local models make mistakes.** They can stall on vague requests, pick the wrong tool, or need a second try.
- **Memory pressure.** A 16 GB GPU cannot keep the large agent model and the small fast model loaded together, so switching costs time.
- **Transport.** The hub speaks plain HTTP and WebSocket. Use it on the local machine or over a private network such as Tailscale.
- **Wake word.** No wake-word model ships; you train or supply one ([voice/wakeword.md](voice/wakeword.md)).
- **Installer** is unsigned.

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
