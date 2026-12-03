# Design decisions

Each short record gives the choice, the reason and the cost, and names where to check it. The overall picture is in
[DESIGN.md](DESIGN.md).

## 1. Language models run locally

- **Choice:** all language, speech-to-text and speech synthesis models run on the owner's hardware; no cloud model API.
- **Why:** an assistant that sees files, mail and the screen should not send them to a model provider.
- **Cost:** needs a capable GPU; small models are less reliable, so the runner carries safeguards; web search and connected accounts still use the network.
- **See:** `hub/models.py`, [PRIVACY.md](PRIVACY.md).

## 2. One hub, thin clients

- **Choice:** one hub holds models, memory and policy; apps and device agents connect to it.
- **Why:** one place decides what is allowed, and any device can join without running models.
- **Cost:** nothing works if the hub is unreachable.
- **See:** `hub/server.py`, `clients/laptop/agent.py`.

## 3. Model roles, chosen by measurement

- **Choice:** code asks for a role (`fast`, `agent`, `vision`), not a model name; each role has a fallback chain.
- **Why:** models change often, and one model cannot be both quick and good at tool use on a 16 GB card.
- **Cost:** loading and swapping models has to be managed.
- **See:** `hub/models.py`, `hub/models.json`, [OLLAMA-RELIABILITY.md](OLLAMA-RELIABILITY.md).

## 4. A model triages messages instead of keyword tables

- **Choice:** one structured call decides "reply" or "task"; every doubt resolves to "task". A small table of unambiguous commands (timers, volume and the like) can be matched without a model (`hub/agent/intents.py`).
- **Why:** keyword lists did not generalise, and a weak model skipped or invented tool calls.
- **Cost:** one extra model call per message.
- **See:** `hub/agent/triage.py`.

## 5. A bounded plan, act, observe loop

- **Choice:** step and time budgets, failures fed back verbatim, no repeat of an identical failed call, a verification nudge, cancellable.
- **Why:** open-ended loops stall or wander, especially with small models.
- **Cost:** long jobs can end with a partial result.
- **See:** `hub/agent/runner.py`.

## 6. Approval gates that fail closed

- **Choice:** calls classed as deleting, sending or spending need a person. Code can raise the model's risk label but never lower it. For shell commands the hub also names risky classes itself (`hub/agent/shellrisk.py`), so the model's label is never what makes one of them free. If there is no one to ask, the answer is no.
- **Why:** the gate takes the model's judgement as one input and does not leave the decision to the model.
- **Cost:** interruptions.
- **See:** `hub/agent/risk.py`, `tests/test_tool_policy.py`.

## 7. Two levels of taint

- **Choice:** web and file text raise a short, light taint; mail, calendar, other private or unknown sources raise a longer, strict one.
- **Why:** third-party text can carry instructions, but a weather lookup should not make everything afterwards ask.
- **Cost:** it tracks sources, not meaning: it cannot tell hostile text from harmless text.
- **See:** `hub/agent/taint.py`.

## 8. Unattended work is a separate, pure decision

- **Choice:** one function decides allow, ask or deny for work nobody is watching, from explicit inputs.
- **Why:** the rules can then be tested as properties, for example "while paused, nothing unattended is allowed".
- **Cost:** every new rule has to be passed in as state.
- **See:** `hub/autonomy/gate.py`, `tests/test_autonomy_gate.py`.

## 9. A deterministic tool router

- **Choice:** word matching plus a phrase table picks about 25 tools per request; `find_tools` fetches more. No model is involved in the choice.
- **Why:** the full tool list did not fit the agent model's context, so the model never saw most of it.
- **Cost:** the phrase table is maintained by hand; a test corpus guards recall.
- **See:** `hub/tools/router.py`, [TOOL-ROUTER.md](TOOL-ROUTER.md), `tests/test_router.py`.

## 10. A grant per device instead of one shared secret

- **Choice:** OAuth device grants with 15-minute access tokens, rotating refresh tokens with reuse detection, and scopes.
- **Why:** losing one device should not expose everything, and revoking it should not disturb the others.
- **Cost:** more moving parts; the shared token still exists for first setup and older clients.
- **See:** `hub/oauth/`, [AUTH.md](AUTH.md).

## 11. Six words tied to the pairing code

- **Choice:** the words compared during pairing are derived from the hub's public key and the one-time code (66 bits).
- **Why:** words made from the public key alone can be imitated by generating keys until they match.
- **Cost:** the person has to compare them.
- **See:** `hub/safety_words.py`, `tests/test_safety_words.py`.

## 12. Wrong pairing codes are delayed, never locked out

- **Choice:** a growing delay per caller; the correct code is always accepted.
- **Why:** a lockout lets anyone on the network stop the owner from pairing.
- **Cost:** the protection rests on the code space, the short lifetime and the delay.
- **See:** [AUTH.md](AUTH.md), `tests/test_pair_delay_only.py`.

## 13. One security contract for connectors

- **Choice:** manifests declare tools, scopes, limits and data egress; writes always ask; results are cleaned and marked untrusted; local-only mode denies anything not classified local.
- **Why:** each new integration should not re-invent its own safety rules.
- **Cost:** adding a connector takes more work.
- **See:** `hub/connectors/registry.py`, [CONNECTORS.md](CONNECTORS.md).

## 14. Assistant-written tools stay fenced

- **Choice:** the Tool Forge is off by default and dry-run only, behind static checks and owner approval.
- **Why:** its sandbox is a restricted child interpreter, which the code itself documents as not a hard security boundary.
- **Cost:** the feature is not usable for real actions.
- **See:** `hub/forge/sandbox_runner.py`.

## 15. One multiply-accumulate unit on the FPGA

- **Choice:** the 40-64-2 network runs time-multiplexed on one unit with weights in block RAM.
- **Why:** the parallel version needs 2,688 multipliers; the Basys 3's XC7A35T has 90 DSP slices, and the Blackboard's XC7Z007S has fewer.
- **Cost:** about 27 microseconds per inference at 100 MHz instead of about 1, which is still far shorter than the 128 ms between inferences.
- **See:** `hardware/rtl/nn_seq.v`, `hardware/tb/tb_nn_seq_equiv.v`.

## 16. Features designed for hardware, with a bit-exact model

- **Choice:** the front end is a fixed-point Fourier transform into 8 log bands over 5 time slots, replacing a floating-point mel spectrogram; a Python model defines the expected bits.
- **Why:** the original features could not be computed in streaming fixed point, and an exact reference makes simulation conclusive about arithmetic.
- **Cost:** coarse features and a weak detector; the network was retrained for them.
- **See:** `hardware/ml/frontend.py`, `hardware/rtl/audio_fe.v`.

## 17. Require consecutive detections

- **Choice:** two positive windows in a row to fire, then a refractory period; the network was also retrained with hard negatives and noise.
- **Why:** on the stand-in test, false wakes fell from about 179 to 0.9 per hour of isolated-word speech.
- **Cost:** detection of the keyword in a stream fell to 57 %.
- **See:** `hardware/rtl/wake_gate.v`, [../hardware/docs/architecture.md](../hardware/docs/architecture.md).

## 18. Two board targets

- **Choice:** the current target is the RealDigital Blackboard (Zynq XC7Z007S), using the programmable logic only. The Basys 3 (Artix-7), which the design was first built for, is kept as the fallback.
- **Why:** the Blackboard adds an ARM core for later work and the design fits it; every block except the board wrapper is shared, so keeping the original target costs little.
- **Cost:** on the Blackboard the serial line needs an external adapter. Simulation and Yosys estimates only, the Pmod pin order is unverified, and nothing has been run on a board.
- **See:** `hardware/rtl/blackboard_top.v`, [../hardware/docs/bringup-blackboard.md](../hardware/docs/bringup-blackboard.md).
