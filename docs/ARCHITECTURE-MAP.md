# Architecture map

A map of the code: what the modules are, how big they are, how they connect, and which files everything leans on.
For what the parts do, read [IRIS-OVERVIEW.md](IRIS-OVERVIEW.md). For why they are built this way, read [DESIGN.md](DESIGN.md)
and [DECISIONS.md](DECISIONS.md).

![Module map: circle size follows module size, line width follows the number of links between modules](graph/overview.svg)

## How this map was made

The numbers come from a knowledge graph built with [graphify](https://pypi.org/project/graphifyy/) 0.9.119 over the files in this
repository. The graph covers code and Markdown structure only, and building it used no language model and no API key.
Test folders, lock files, PCB data and weight files were left out. The compact result is committed as [graph/graph-summary.json](graph/graph-summary.json); the full graph
(about 18 MB) is not.

| | |
| --- | --- |
| Nodes | 18,466 |
| Edges | 50,380 (48,191 read directly from the source, 2,189 inferred) |
| Communities | 510 |

Read it with care: calls are matched by name, so a very common method name can collect links that are not real, and the
clients talk to the hub over WebSocket and REST, which a code graph does not see.

## Request path

This is the path a request takes, checked against the imports in the named files.

```mermaid
flowchart TD
  C["Client: orb, Command Center, voice"] -->|WebSocket /ws, auth first| S["hub/server.py"]
  S --> B["hub/brain.py"]
  B -->|triage on the fast model| D{"reply or task?"}
  D -->|reply| R["streamed answer"]
  D -->|task| N["hub/agent/runner.py"]
  N --> RT["hub/tools/router.py<br/>short tool list"]
  N -->|every tool call| G["hub/agent/risk.py + hub/agent/taint.py"]
  G --> A["hub/autonomy/gate.py<br/>unattended work"]
  A -->|needs a person| K["approval card"]
  A -->|allowed| T["hub/tools/registry.py"]
  K -->|approved| T
  T --> X["tool module, connector, MCP server or skill"]
  X --> M[("hub/memory.py: SQLite")]
  X --> E["hub/events.py: activity feed"]
  E --> C
```

## Module links

The heaviest links between modules (edges that cross a module boundary). `hub` means the files directly in `hub/`.

```mermaid
flowchart LR
  core["hub core"] ---|416| autonomy["hub/autonomy"]
  core ---|402| tools["hub/tools"]
  core ---|192| agent["hub/agent"]
  connectors["hub/connectors"] ---|167| tools
  agent ---|134| autonomy
  core ---|112| oauth["hub/oauth"]
  autonomy ---|98| tools
  core ---|97| connectors
  agent ---|91| tools
  core ---|89| proactive["hub/proactive"]
  core ---|86| forge["hub/forge"]
  forge ---|77| tools
  autonomy ---|63| forge
```

## Modules by size

| Module | Nodes | Role |
| --- | --- | --- |
| `hub/tools` | 2,924 | Tool families, registry and router |
| `hub` (top level) | 2,509 | Server, turn loop, model router, memory, settings, health checks, auth |
| `hub/autonomy` | 1,637 | Approvals, grants, budgets, plans, circuit breaker, kill switch |
| `hub/connectors` | 1,455 | Connector framework and the Google, Microsoft, GitHub, Canvas, feeds, notes, city and weather connectors |
| `clients/laptop/src` | 1,411 | React interface: views, components, store, hub client |
| `hub/forge` | 953 | Tool Forge (assistant-drafted tools, off by default) |
| `hub/agent` | 711 | Triage, task runner, risk and taint rules, prompts, procedures |
| `hub/proactive` | 531 | Sensors, routines, policy |
| `clients/laptop` (Python and root files) | 530 | Command-line client, device agent, pairing client |
| `clients/laptop/electron` | 392 | Desktop shell |
| `voice` | 376 (plus `voice/training` 152) | Voice pipeline and wake-word training |
| `hub/oauth` | 263 | Device grants and pairing |
| `hub/livecams`, `hub/research`, `hub/personal` | 257, 254, 232 | Public live feeds, research, personal model |
| `hardware/ml` | 150 | Training, quantization and bit-exact reference models |

The Verilog in `hardware/rtl/` is small next to the software and is described in
[../hardware/docs/architecture.md](../hardware/docs/architecture.md).

## Most connected files

A change in one of these has the widest reach.

| File | Links | Why it is central |
| --- | --- | --- |
| `hub/memory.py` | 185 | The single SQLite layer; most subsystems open the database through it |
| `hub/models.py` | 160 | Model router: roles, timeouts, retries, fallbacks, which model stays loaded |
| `hub/server.py` | 153 | FastAPI app, WebSocket endpoints, routers, startup |
| `hub/agent/risk.py` | 147 | The approval and taint gate |
| `hub/tools/registry.py` | 146 | Tool definitions and dispatch |
| `clients/laptop/src/components/CommandCenter.jsx` | 132 | The full-window shell of the app |
| `hub/agent/runner.py` | 125 | The plan, act, observe loop |
| `hub/tools/media_tools.py` | 123 | Largest single tool module |
| `hub/tools/doc_edit.py` | 116 | Document editing tools |
| `clients/laptop/src/lib/store.js` | 115 | Client state |

## Largest communities

graphify groups densely connected nodes. The names below were chosen from each group's members.

| Size | Community | Main members |
| --- | --- | --- |
| 256 | Hub services and logging | `server.py`, the logging page, the autonomy hookup |
| 199 | Client view parts | `api()`, `Chip`, `Empty`, `ErrorNote` |
| 173 | Proactive plays | `ProactiveRuntime`, `PlayRunner`, `PlayState` |
| 170 | Command Center shell | `CommandCenter.jsx`, `Ambient.jsx`, `useStore()` |
| 165 | Task runner | `runner.py`, `TaskContext`, the autonomy gate call |
| 149 | Approval flow | `risk.py`, `request_confirmation()`, `is_read_only()` |
| 146 | File tools | `files_meta.py`, `file_system.py`, `is_protected()` |
| 136 | Autonomy health and self-checks | `selfeval.py`, `selfcheck.py` |
| 131 | Connector framework | `Connector`, `Registry`, `Manifest` |

## What the map shows

- Tool families do not depend on each other. They meet only in the registry, the policy tables and the risk gate, so a
  family can be added without touching the rest.
- The risk gate sits between every source of actions and the tools. Chat tasks, scheduled work, proactive plays and
  assistant-drafted tools all pass through it.
- Storage goes through a single point. New tables use the migration path in `hub/memory.py`.
