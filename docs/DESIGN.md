# IRIS design

This page describes how the system is put together and the trade-offs behind it. Short records of individual choices are in
[DECISIONS.md](DECISIONS.md); the code map is in [ARCHITECTURE-MAP.md](ARCHITECTURE-MAP.md).

## Goals and constraints

- A personal assistant that plans multi-step work, recovers from failures, notices things and can act on your devices.
- Models run on hardware you own. The reference machine has a 16 GB GPU, and that limit shapes much of the design.
- It can run commands and touch accounts, so the model's output never grants permission.
- Usable by voice or text, from more than one device.

## Shape

```mermaid
flowchart LR
  subgraph Clients
    UI["App: orb and Command Center"]
    CLI["Voice and text client"]
    AG["Device agent"]
  end
  subgraph Hub["Hub (one process on the GPU PC)"]
    GW["Auth + WebSocket + REST"]
    TL["Triage and turn loop"]
    RN["Task runner"]
    RO["Tool router"]
    GATE["Risk, taint and autonomy gates"]
    REG["Tool registry"]
    DB[("SQLite")]
  end
  OL["Ollama"]
  EXT["Web and connected accounts"]
  UI <--> GW
  CLI <--> GW
  AG <--> GW
  GW --> TL --> RN
  RN --> RO
  RN --> GATE --> REG
  REG --> DB
  REG --> EXT
  REG --> AG
  TL --> OL
  RN --> OL
```

**Hub and spoke.** All reasoning, memory and policy live in one hub process. Clients render state, capture input and carry out
actions the hub has already cleared. One place decides what is allowed, and a new device needs no models. The cost is that the hub
has to be reachable.

## A turn

1. A message arrives over an authenticated WebSocket.
2. The small `fast` model triages it as a plain reply or a task. Any doubt or error counts as a task, because treating a task as chat
   invites invented results, while the reverse costs one extra round.
3. A reply streams straight back. A task goes to the runner, which loops: think, call tools, observe, adjust.
4. The runner is bounded by a step budget and a wall-clock budget. A failed call is returned to the model word for word with a note
   to try something else, an identical failed call is not run twice, and an action with a side effect gets a nudge to verify it.
5. Every step is published as an activity event. The app shows these events live, and they are stored for later.

## Fitting a small context

The registry holds 383 tool definitions. Their descriptions alone are far larger than the agent model's 16k-token window, so a
deterministic router picks a short list for each request, and the model can ask for more with `find_tools`. See
[TOOL-ROUTER.md](TOOL-ROUTER.md). The router changes only what the model can see; the gates still judge every call.

## Safety model

Three layers decide whether a call needs a person:

| Layer | Question | Code |
| --- | --- | --- |
| Risk | Can this call delete, send or spend? The model declares it; heuristics can raise it, never lower it | `hub/agent/risk.py` |
| Taint | Has third-party text entered the conversation? Then fewer calls run freely | `hub/agent/taint.py` |
| Autonomy | Is a person watching? If not: grants, dial levels, budgets, circuit breaker, pause switch | `hub/autonomy/gate.py` |

With nobody to ask, the answer is no. The autonomy decision is a pure function with no input or output, so its rules can be checked
with property-based tests.

**Trade-off.** Strict taint after reading private data means more approval cards. Two narrow relaxations reduce the noise: "allow
for this task" for the exact same call under light taint, and an exemption for a call whose whole content the owner typed.

**What this does not do.** It does not detect prompt injection. It limits what injected text can cause without a person's
approval, and a person who approves without reading removes that limit.

## Identity and devices

Each device holds its own revocable OAuth grant with a scope. Pairing uses a short single-use code and six words derived from the
hub's public key and that code, so the person can check they reached their own hub. Details and the threat model: [AUTH.md](AUTH.md).

The hub itself speaks plain HTTP. Encryption between devices is left to a private network such as Tailscale, and clients refuse
other plaintext addresses by default.

## Connectors

Third-party services share one contract: a manifest declares tools, scopes, limits and what data leaves the machine; every call
passes one function that applies the switches and rate limits; results are cleaned and marked untrusted. A connector cannot replace
a built-in tool or clear its own untrusted mark. [CONNECTORS.md](CONNECTORS.md).

## Models on one GPU

`hub/models.py` maps roles to Ollama models with a fallback chain, a wall-clock timeout and one retry. The large agent model is
loaded last at startup so it stays resident, and low-stakes small calls can be served by whichever model is already loaded rather
than forcing a swap. [OLLAMA-RELIABILITY.md](OLLAMA-RELIABILITY.md).

## Storage

One SQLite database holds conversations, facts, procedures, activity and schedules, with schema versions and migrations in one
module. This keeps backup and deletion simple, but it also makes that module the most connected file in the code base.

## Hardware path

The FPGA track rebuilds the wake-word step in logic: I2S microphone input, a fixed-point front end, a 40-64-2 network on a single
multiply-accumulate unit, a gate that requires consecutive detections, and one byte over a serial line to the voice pipeline.
Python reference models and Verilog testbenches are compared bit for bit. The track targets the RealDigital Blackboard
(Zynq-7007S), with the Basys 3 as the original target and fallback. It is verified in simulation only, uses the stand-in word
"marvin", and scores below the software detector on their (different) tests.
[../hardware/docs/architecture.md](../hardware/docs/architecture.md).
