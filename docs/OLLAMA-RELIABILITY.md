# Ollama reliability

Ollama can wedge: a request that needs a model swap is accepted and then never sends a
byte, while the already-resident model keeps answering. It was triggered twice by the direct
`look` vision swap (gemma4:12b) while gpt-oss:20b was resident. The hub cannot fix Ollama,
but it now avoids the trigger, notices fast, says so honestly and keeps working.

Code: `hub/models.py` (swap lock, vision policy, health-aware planning) and
`hub/ollama_health.py` (state, canary, notices, the restart itself) and `hub/autonomy/supervisor.py`
(when to restart).

## 1. Swap serialization
Any request for a model `/api/ps` does not list as resident takes ONE async lock until its
first byte arrives (the load is done) or it fails. Loads never overlap; a waiter re-checks
residency after getting the lock, so two agent calls cost one load. `warm()` and the vision
restore use the same lock. The load is bounded by the first-token window
(`IRIS_FIRST_TOKEN_LOAD_S`, 90 s); cancelling closes the HTTP stream (which aborts Ollama's
side) and then verifies state via `/api/ps` plus a canary. Waiting for the lock is not
charged to the turn's stall budget.

## 2. Vision policy
Before loading the vision model while others are resident the hub compares resident
`size_vram` + the vision model's size against VRAM (`nvidia-smi`, else `IRIS_VRAM_GB`,
default 16, minus `IRIS_VRAM_MARGIN_GB`). If it would overflow, i.e. Ollama would evict the
agent model on its own (the wedge trigger), the hub instead:
1. waits up to 30 s for in-flight agent calls (else the `look` fails with "agent busy, try
   again" rather than evicting a model mid-generation),
2. emits the activity "Switching to the vision model, about 20 s",
3. unloads the resident model explicitly (`keep_alive: 0`) and verifies via `/api/ps`,
4. runs vision holding the lock for the whole call,
5. afterwards unloads vision and reloads the agent model in the background
   ("Vision done, reloading the agent model").
If the vision model fits next to the agent model nothing is touched.

## 3. Stall detection (never on a timer)
A canary is a 1-token `/api/generate` on the resident model with a 15 s timeout. It runs
only after a first-token/inactivity stall or a cancel, only when no agent call is in flight,
single-flight and rate limited (`IRIS_CANARY_MIN_GAP_S`).
- Resident model answers: Ollama is `ok`; a stalled *swap target* is marked stalled for 3 min
  (`IRIS_MODEL_STALL_TTL_S`). Roles degrade to the resident model (agent/fast/code); vision has
  no stand-in and fails fast.
- Canary fails: Ollama is `degraded`. Every turn now fails immediately with
  "Ollama stopped responding ... restart it: <commands>" instead of hanging 75 s. While
  degraded, the next request re-probes at most every 20 s, so recovery is noticed without a timer.
- Surfaces: `GET /status` -> `ollama` (`status`, `reason`, `stalled_models`, `canary`, `fix`),
  `/api/models` -> `ollama`, an activity event on each transition, and `python -m hub.doctor`
  (`Ollama responsiveness`: FAIL with the exact fix, plus a live 1-token test).

Manual fix (also printed in the notice):
```
Stop-Process -Name 'ollama app','ollama' -Force
Start-Process "$env:LOCALAPPDATA\Programs\Ollama\ollama app.exe"
ollama serve        # only if http://localhost:11434 still does not answer
ollama ps
```

## 4. Automatic recovery (on by default)
Setting `ollama_auto_restart` (default **true**; changing it through the hub settings needs the admin scope). The
supervisor (`hub/autonomy/supervisor.py`) restarts a `degraded` Ollama only when all of these hold:
- the setting is on,
- the configured Ollama address is loopback (`localhost`, `127.0.0.1` or `::1`),
- no foreground turn is in flight (the restart waits, then checks the canary again),
- at least 10 minutes have passed since the last restart before a new episode starts,
- fewer than `supervisor_restarts_per_day` (default 3) restarts happened in the last 24 hours.

A restart is verified by `/api/version` plus a canary within 30 s. A failed one is retried once after a delay; after
two failed attempts the supervisor gives up and tells the owner, and stays given up until the hub restarts. While
Ollama is degraded, restarting or on probation, background work is limited to watching and notifying. Two good
canaries five minutes apart end probation.

What gets stopped (`restart_ollama`): the `ollama serve` process that the hub itself launched in an earlier restart,
while it is alive; otherwise only the process listening on the configured Ollama port on a loopback or wildcard
address, after checking that it is an `ollama` binary. If something else owns the port, nothing is killed. Other
processes named ollama are left alone. The hub then starts `ollama serve` (or the Ollama app when `ollama` is not on
PATH), unless something is already listening again.

If the supervisor is not running, `hub/ollama_health.py` restarts with the same setting and process rules, limited
only by a cooldown (`IRIS_OLLAMA_RESTART_COOLDOWN_S`, 600 s).

## Testing
`tests/fake_ollama.py` is a fake Ollama (httpx transport: residency, load delay, wedged swap,
wedged server, call log). `tests/test_ollama_reliability.py` covers hang on swap, slow-but-alive
load, cancel mid-load, canary fail/recover, serialization, vision unload/restore, `/status`,
doctor and the automatic restart. Health machinery is off by default in the suite
(`IRIS_OLLAMA_HEALTH=0` in conftest); the tests turn it on. `IRIS_OLLAMA_HEALTH=0` also
disables it in production.

## 5. One num_ctx per model (no reload churn)
Ollama RELOADS a model whenever a request's `num_ctx` differs from the loaded one. The QA wedge
log showed gpt-oss:20b resident at 4096 while the hub asked for 16384. Rules now:
- `models.num_ctx_for(model)` is the single source: `"num_ctx": {"<model>": N}` in `models.json`
  if present, else the max over the roles that use the model (fast 8192, agent/code 16384, vision 8192).
- Every caller uses it: hub calls, `warm()`, vision/`look`, proactive/background calls (all via
  `models.chat`), the canary and the doctor test (they send the context `/api/ps` reports), and
  `scripts/dev-hub.mjs` preload (same table + override).
- A request smaller than the resident context reuses the resident one (`effective_num_ctx`); a larger
  one is honoured but logged once (`resident at context X but Y was requested`), since it forces a
  reload. `warm()` skips a model that is already loaded with enough context.
- `/api/models` lists `context_length` and `wanted_ctx` per loaded model.

## 6. Persistent Ollama log
The restart helper relaunches `ollama serve` with stdout/stderr appended to
`%LOCALAPPDATA%\IRIS\logs\ollama.log` (or `IRIS_LOG_DIR`), so a wedge leaves evidence.
To get the same when starting Ollama by hand: `ollama serve >> "$env:LOCALAPPDATA\IRIS\logs\ollama.log" 2>&1`.

## Related latency fix
"what's on example.com" took 38 s end to end: a triage model call (possibly a model swap to the fast
model) before the agent's two rounds. Requests naming a page/URL are now routed straight to the agent
(`webneed.mentions_page`); the fetch itself is sub-second.
