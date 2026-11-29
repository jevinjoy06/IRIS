"""User-tunable hub settings, persisted in the ``settings`` table.

A fixed schema (name → type, default) rather than a free-form KV store, so a
PATCH from a client can't plant arbitrary keys and every reader gets a typed
value with a sane default even on a fresh database.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import sqlite3
from datetime import datetime
from typing import Any

from hub import memory

log = logging.getLogger("iris.settings")

# name -> (python type, default). bool before int matters for validation:
# bool is a subclass of int.
SCHEMA: dict[str, tuple[type, Any]] = {
    "quiet": (bool, False),                # pause proactive notifications
    "proactive_enabled": (bool, True),     # master switch for the proactive engine
    "quiet_hours": (str, "23:00-07:30"),   # "22:00-07:00" or "" for none (plays honour the minutes)
    "allow_autonomous_exec": (bool, False),  # let unattended (proactive) tasks run exec/write/fetch without a card
    "labs_enabled": (bool, False),         # V1-01: the one switch for unfinished features (hub/labs.py MANIFEST); env IRIS_LABS wins
    "mcp_enabled": (bool, True),           # kill switch for the MCP client bridge (hub/mcp.json servers)
    "google_enabled": (bool, True),        # run the Google poller + tools (when authorized)
    "connectors_enabled": (bool, True),    # global kill switch for hub/connectors (env IRIS_CONNECTORS=0 also)
    "live_ingest_enabled": (bool, False),  # OPT-IN kill switch: the hub may sample terms-reviewed public live feeds (env IRIS_LIVE_INGEST=0 also)
    "local_only_mode": (bool, False),      # nothing leaves this machine: no cloud connectors, no web tools (env IRIS_LOCAL_ONLY=1)
    "connectors_disabled": (str, ""),      # comma-separated connector ids switched off individually
    "connectors_opt_in": (str, ""),        # comma-separated ids of OPT-IN-ONLY connectors (registry.OPT_IN_ONLY, e.g. grades) the owner switched ON
    "context_enabled": (bool, True),
    "screen_titles_in_prompt": (bool, False),  # true: fenced window titles in prompts (lets "this"/"here" resolve) but a hostile page title can try to steer the agent; default off = app name only       # accept/use device screen context
    "context_clipboard_preview": (bool, False),  # show clipboard text previews to the model (hash only by default)
    "routines_enabled": (bool, True),      # mine routines and emit "usual time" signals
    "system_sensor_enabled": (bool, True), # CPU/RAM/disk/GPU/Ollama signals
    "ollama_auto_restart": (bool, True),   # restart a wedged LOCAL Ollama (supervisor: 10 min cooldown, 3/day, never mid-turn); owner can turn off
    "step_budget": (int, 12),              # agent steps per task
    "task_timeout_s": (int, 240),          # wall-clock budget per task
    "conversation_resume_minutes": (int, 120),  # a new socket attaches to the live thread if its last turn is newer than this
    # --- proactivity plays (hub/proactive/plays) ---
    "plays_enabled": (bool, True),                # master switch for the plays runner
    "plays_disabled": (str, "[]"),                # JSON list of play ids switched off
    "plays_shadow_days": (int, 3),                # new plays only log "would have said" for this many days
    "plays_polish": (bool, False),                # let the fast model polish template wording (never facts)
    "proactive_interrupts_per_day": (int, 4),     # speech + OS toast budget (critical is exempt)
    "proactive_speech_per_day": (int, 3),         # subset of the interrupts that may be spoken
    "proactive_cards_per_day": (int, 12),
    "proactive_speak": (bool, False),             # OPT-IN: speak urgent proactive items aloud on the hub's voice
    "proactive_toast": (bool, True),              # OS toast for urgent items when the window is in the background
    "proactive_gpu_s_per_day": (int, 600),
    "places": (str, "[]"),                        # JSON [{name, match, travel_min}]
    "repos_watch": (str, "[]"),                   # JSON list of repo paths the end-of-day wrap-up may inspect
    "courses": (str, "[]"),                       # JSON [{id, match, folder}]
    "briefing_window": (str, "06:00-11:00"),
    "eod_window": (str, "18:00-23:00"),
    "premeeting_lead_min": (int, 20),
    # --- autonomy v2 (design section 11; hub/autonomy/*) ---
    "autonomy_executor_enabled": (bool, False),   # OPT-IN: run the unattended goal executor (env IRIS_GOAL_EXECUTOR=1 also)
    "autonomy_paused": (bool, False),             # master kill switch (env IRIS_AUTONOMY=0 also pauses)
    "autonomy_dial": (str, "{}"),                 # JSON {domain[@device]: "L0".."L3"}; {} = built-in defaults
    "bg_episodes_per_day": (int, 40),             # autonomous goal episodes per day
    "bg_gpu_s_per_day": (int, 1800),              # background model seconds per day
    "trigger_fires_per_day": (int, 60),
    # DEPRECATED aliases: attention uses min(these, proactive_speech_per_day / proactive_cards_per_day) when both set
    "spoken_nudges_per_day": (int, 8),
    "cards_per_day": (int, 20),
    "retention_backups": (int, 7),                # V1-15: daily backups kept (1-365); 0 = keep every backup (uses more disk)
    "briefing_evening": (str, "21:00"),           # evening digest fallback time, "HH:MM" or "" for none
    # (briefing_morning was removed: the shipped briefing_window governs the morning briefing)
    "bg_tokens_per_day": (int, 600000),           # background model tokens per day (R06 ledger)
    "bg_actions_per_day": (int, 60),              # unattended side-effecting calls per day
    "approval_exec_window_s": (int, 120),         # an AC call must run within this long of its approval (I0)
    "approval_park_h": (int, 12),                 # how long a parked goal approval waits for the owner
    "undo_window_min": (int, 10),
    "quarantine_days": (int, 14),
    "breaker_repeat_per_h": (int, 3),
    "supervisor_restarts_per_day": (int, 3),
    "owner_name": (str, ""),                      # what IRIS calls you; "" = fall back to the 'name' memory fact, else "the user"
    "persona_humor": (int, 1),                    # 0 none .. 3 playful; 1 = today's dry tone
    "persona_verbosity": (str, "normal"),         # terse | normal | chatty
    "followups_enabled": (bool, True),
    "file_watch_dirs": (str, "[]"),               # JSON list of directories the file watcher may report on
    "eval_corpus_consent": (bool, False),
    "selfeval_sample_pct": (int, 5),
    "fast_intents_enabled": (bool, True),          # P04b: built-in commands (timers, media, volume, time, open app) skip the model
    "plan_card_enabled": (bool, False),           # P01c: multi-step tasks show a plan card first (needs a client that renders it)
    "guard_rules": (str, "[]"),                   # P08: JSON list of owner guard rules (hub/autonomy/rules.py); tighten-only
    "dev_projects": (str, "[]"),                  # W4-b: JSON [{name, root, test_argv, lint_argv}] the run_tests / lint_run tools may run (ADMIN_ONLY, never model-writable)
    "serial_allowed_ports": (str, "[]"),          # W4-e: JSON [{port, baud, purpose}] the serial tools may open (ADMIN_ONLY, never model-writable)
    # --- Tool Forge (docs/plans/2026-11-21-tool-catalog-and-forge.md 6.9/6.14); ALL ADMIN_ONLY, never model-writable ---
    "forge_enabled": (bool, False),               # forge master switch (also needs Labs on); `python -m hub kill` / `forge off` clear it; env IRIS_FORGE=0 wins
    "forge_max_tier": (str, "quarantined"),       # highest tier the hub will honour for any forged tool (enum _ENUMS)
    "forge_sandbox_s_per_day": (int, 600),        # forge sandbox CPU-seconds per day, all tools
    "forge_drafts_per_day": (int, 5),
    "forge_test_runs_per_day": (int, 30),
    "forge_proposals_per_day": (int, 1),
    "forge_proposals_enabled": (bool, False),     # F4-b: the proposer may offer "should I write you a tool?" cards (also needs Labs + forge_enabled)
    "hub_display_name": (str, ""),                # R4-02: how other devices list this hub; "" = "IRIS on <this PC's name>"
    # --- ME-01 semantic memory (docs/SEMANTIC-MEMORY.md). ADMIN-ONLY (SA-ME01 F2): it widens what reaches the model prompt
    # (vector-only hits need no keyword overlap), loads a model from disk and starts a thread that embeds every fact;
    # no memory text leaves the PC.
    "semantic_memory_enabled": (bool, False),     # hybrid keyword+embedding recall; stays keyword-only until a local embedder is available
    # --- BR-06 rolling summary (docs/ROLLING-SUMMARY.md). NOT admin-only, by decision: it only compresses turns the model already
    # saw verbatim, as fenced derived data in a USER-role message; it grants no tool, never touches policy/autonomy/taint.
    "rolling_summary_enabled": (bool, False),      # notes about the older part of a long thread, built lazily by the fast role after a turn
    # --- ME-04 memory upkeep (docs/MEMORY-UPKEEP.md). ADMIN-ONLY: it changes what is recalled (merges near-duplicates,
    # decays and archives facts). Reversible (`python -m hub memory upkeep --undo <run>`), never deletes, text never logged.
    "memory_upkeep_enabled": (bool, False),       # periodic idle-only upkeep job; also needs the hub running
    "memory_upkeep_dry_run": (bool, True),        # True: the job only REPORTS what it would merge/archive/decay
    "memory_upkeep_max_changes": (int, 50),       # facts merged away + archived per run
    "memory_upkeep_min_age_days": (int, 14),      # facts younger than this are never touched
    # --- Autonomy v2 C23/C25/C26 (docs/AUTONOMY-SELFCHECK.md). ALL default off and ADMIN-ONLY: each widens what IRIS does
    # on its own (model calls on extra text, re-running a turn, grading turns in the background).
    "open_loops_enabled": (bool, False),          # C23: the fact extractor also records pending things; follow-up nudges (also needs followups_enabled)
    "selfcheck_enabled": (bool, False),           # C25: deterministic per-turn detectors write turn_flags and count on the bus (no model)
    "selfcheck_recovery_enabled": (bool, False),  # C25: one bounded plan-B attempt per detector per task (needs selfcheck_enabled)
    "selfeval_enabled": (bool, False),            # C26: background-lane sampler grades turns (needs selfeval_sample_pct > 0)
    # --- PM-02 personal model (docs/PERSONAL-MODEL.md, docs/plans/2026-11-22-personal-model-design.md section 8).
    # ALL default OFF and ADMIN-ONLY: they widen what IRIS records about the owner and what reaches the model prompt.
    # INV-1: none of them is read by risk / gate / approval code; learned preferences never loosen a gate.
    "personal_model_enabled": (bool, False),      # master switch: with it off nothing is learned, stored, shown or injected
    "personal_learning_enabled": (bool, False),   # may IRIS write profile items from what the owner says (needs the master switch)
    "personal_voice_learning": (bool, False),     # statements heard by voice may create PENDING cards only (never active items)
    "personal_card_enabled": (bool, False),       # inject the fenced profile card (<= 600 chars) before the user message
    "personal_observe_enabled": (bool, False),    # daily behavioural observer job (habits/tech as pending cards)
    "personal_style_autoapply": (bool, False),    # bounded, reversible learned verbosity / explain depth (one step per 7 days)
    "personal_proactive_enabled": (bool, False),  # interests/routines may rank and time items proactive plays already gathered
    "personal_cat_health": (bool, False),            # opt-in: may a STATED health item be kept (always pending first)
    "personal_cat_religion": (bool, False),          # opt-in: may a STATED religion item be kept (always pending first)
    "personal_cat_politics": (bool, False),          # opt-in: may a STATED politics item be kept (always pending first)
    "personal_cat_sexuality": (bool, False),         # opt-in: may a STATED sexuality item be kept (always pending first)
    "personal_cat_immigration": (bool, False),       # opt-in: may a STATED immigration item be kept (always pending first)
    "personal_cat_finances": (bool, False),          # opt-in: may a STATED finances item be kept (always pending first)
    "personal_cat_minors": (bool, False),            # opt-in: may a STATED minors item be kept (always pending first)
    "personal_cat_location": (bool, False),          # opt-in: may a STATED location item be kept (always pending first)
    "personal_retention_days": (int, 90),         # behaviour signals (no text) are deleted after this many days (7-365)
    "personal_learning_paused": (str, ""),        # ISO time learning is paused until; a client may only EXTEND it (later time); clearing / shortening needs admin (admin_keys, SA-PM1 M5)
    # --- Wave 6 foundation (docs/WAVE6-FOUNDATION.md). ALL ADMIN_ONLY, never model-writable, self-governance-scanned.
    "hw_toolchains": (str, "[]"),                 # W6-00b: JSON [{name, exe}]: programs hub/tools/toolchain.py may run (a wrong entry is code execution)
    "wol_devices": (str, "[]"),                   # W6-00b: JSON [{name, mac, broadcast}]: the only machines a wake-on-LAN tool may target
    "public_api_contact": (str, ""),              # W6-00b: optional contact appended to the public-API User-Agent ("" = none)
    "sqlite_allowed": (str, "[]"),                # W6-00b: JSON list of absolute .db/.sqlite paths a sqlite read tool may open
    "git_write_allow_branches": (str, "[]"),      # W6-00b: JSON list of exact protected-branch names git_write may commit on (read by hub/tools/git_write.py)
}

# JSON-valued string settings may be longer than the default 200 characters.
_LONG_STR = frozenset({"plays_disabled", "places", "repos_watch", "courses", "file_watch_dirs", "autonomy_dial", "guard_rules", "dev_projects", "serial_allowed_ports", "hw_toolchains", "wol_devices", "sqlite_allowed", "git_write_allow_branches"})
_JSON_DICT = frozenset({"autonomy_dial"})  # JSON objects (every other long string is a JSON list)
_ENUMS: dict[str, tuple[str, ...]] = {
    "persona_verbosity": ("terse", "normal", "chatty"),
    "forge_max_tier": ("draft", "quarantined", "approved_per_call", "approved_for_task", "trusted"),
}
_OWNER_NAME = re.compile(r"(?=.{1,30}$)[^\W\d_](?:[^\W\d_]|[ '.\-])*")
_HHMM = frozenset({"briefing_evening"})

_LIMITS: dict[str, tuple[int, int]] = {
    "retention_backups": (0, 365),
    "memory_upkeep_max_changes": (1, 500),
    "memory_upkeep_min_age_days": (1, 3650),
    "step_budget": (1, 40),
    "task_timeout_s": (10, 3600),
    "conversation_resume_minutes": (1, 10080),
    "plays_shadow_days": (0, 30),
    "proactive_interrupts_per_day": (0, 50),
    "proactive_speech_per_day": (0, 50),
    "proactive_cards_per_day": (0, 100),
    "proactive_gpu_s_per_day": (0, 86400),
    "premeeting_lead_min": (1, 180),
    "bg_episodes_per_day": (0, 1000),
    "bg_gpu_s_per_day": (0, 86400),
    "trigger_fires_per_day": (0, 1000),
    "spoken_nudges_per_day": (0, 50),
    "cards_per_day": (0, 200),
    "bg_tokens_per_day": (0, 100_000_000),
    "bg_actions_per_day": (0, 10000),
    "approval_exec_window_s": (5, 600),
    "approval_park_h": (1, 168),
    "undo_window_min": (0, 1440),
    "quarantine_days": (1, 365),
    "breaker_repeat_per_h": (1, 100),
    "supervisor_restarts_per_day": (0, 50),
    "persona_humor": (0, 3),
    "selfeval_sample_pct": (0, 100),
    "forge_sandbox_s_per_day": (0, 86400),
    "forge_drafts_per_day": (0, 100),
    "forge_test_runs_per_day": (0, 1000),
    "forge_proposals_per_day": (0, 10),
    "personal_retention_days": (7, 365),
}


# ---------------------------------------------------------------------------------------------- Wave 6 validators
HW_TOOLCHAIN_NAMES = ("iverilog", "vvp", "verilator", "yosys", "kicad-cli", "tectonic", "latexmk", "ngspice", "vivado", "code")
_W6_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
_W6_MAC = re.compile(r"(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}", re.I)
_W6_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/+-]{0,99}")
_W6_DB_EXT = (".db", ".sqlite", ".sqlite3", ".db3")
_W6_MAX_ENTRIES = 20
_W6_CTRL = re.compile("[\x00-\x1f\x7f-\x9f​-‏‪-‮⁦-⁩﻿]")


def _w6_abs_path(raw: Any, what: str) -> str:
    """An absolute, plain local path string (no UNC / device prefix, no ADS, no control chars). Returns its real path."""
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 400 or _W6_CTRL.search(raw) or '"' in raw:
        raise ValueError(f"{what} must be a plain absolute path")
    if raw.startswith(("\\\\", "//")):
        raise ValueError(f"{what}: UNC and device paths are not allowed")
    if not os.path.isabs(raw):
        raise ValueError(f"{what} must be an absolute path")
    if os.name == "nt" and ":" in raw[2:]:
        raise ValueError(f"{what}: alternate data streams are not allowed")
    if ".." in re.split(r"[\\/]", raw):
        raise ValueError(f"{what}: '..' is not allowed")
    return os.path.realpath(raw)


def _hub_data_dir():
    return memory._db_path().parent


def _w6_not_hub_owned(real: str, what: str) -> None:
    """Refuse the hub's own data directory and protected locations (the DB, tokens, .env, secret stores)."""
    from pathlib import Path
    from hub.tools import file_system
    if file_system.is_protected(Path(real)):
        raise ValueError(f"{what} is a protected location")
    data_dir = os.path.normcase(os.path.realpath(str(_hub_data_dir())))
    n = os.path.normcase(real)
    try:
        inside = os.path.commonpath([n, data_dir]) == data_dir
    except ValueError:
        inside = False
    if inside:
        raise ValueError(f"{what} may not be inside the hub's own data folder")


def _w6_list(key: str, value: str) -> list:
    data = json.loads(value or "[]")
    if len(data) > _W6_MAX_ENTRIES:
        raise ValueError(f"{key}: at most {_W6_MAX_ENTRIES} entries")
    return data


def _w6_dump(key: str, data: list) -> str:
    out = json.dumps(data, separators=(",", ":"))
    if len(out) > 4000:
        raise ValueError(f"{key} is too long once normalised (max 4000 chars)")
    return out


def _v_hw_toolchains(key: str, value: str) -> str:
    out, seen = [], set()
    for i, ent in enumerate(_w6_list(key, value)):
        if not isinstance(ent, dict) or set(ent) != {"name", "exe"}:
            raise ValueError(f"{key}: entry {i} must be an object with exactly name and exe")
        name = ent["name"]
        if name not in HW_TOOLCHAIN_NAMES:
            raise ValueError(f"{key}: name must be one of {', '.join(HW_TOOLCHAIN_NAMES)}")
        if name in seen:
            raise ValueError(f"{key}: duplicate toolchain {name}")
        seen.add(name)
        real = _w6_abs_path(ent["exe"], f"{key} exe")
        if not real.lower().endswith(".exe"):
            raise ValueError(f"{key}: exe must be a .exe file (never .bat/.cmd/.ps1)")
        if not os.path.isfile(real):
            raise ValueError(f"{key}: exe does not exist")
        _w6_not_hub_owned(real, f"{key} exe")
        out.append({"name": name, "exe": real})
    return _w6_dump(key, out)


def _v_wol_devices(key: str, value: str) -> str:
    out, seen = [], set()
    for i, ent in enumerate(_w6_list(key, value)):
        if not isinstance(ent, dict) or not {"name", "mac"} <= set(ent) or set(ent) - {"name", "mac", "broadcast"}:
            raise ValueError(f"{key}: entry {i} must be an object with name, mac and optional broadcast")
        name, mac = ent["name"], ent["mac"]
        if not isinstance(name, str) or not _W6_NAME.fullmatch(name):
            raise ValueError(f"{key}: name must match [a-z0-9][a-z0-9_-]{{0,39}}")
        if name in seen:
            raise ValueError(f"{key}: duplicate device {name}")
        seen.add(name)
        if not isinstance(mac, str) or not _W6_MAC.fullmatch(mac):
            raise ValueError(f"{key}: mac must look like aa:bb:cc:dd:ee:ff")
        norm = mac.lower().replace("-", ":")
        digits = norm.replace(":", "")
        if set(digits) <= {"0"} or set(digits) <= {"f"}:
            raise ValueError(f"{key}: that is not a device MAC address")
        if int(norm[:2], 16) & 1:
            raise ValueError(f"{key}: multicast/broadcast MAC addresses are not allowed")
        bc = ent.get("broadcast", "255.255.255.255")
        try:
            ip = ipaddress.IPv4Address(bc) if isinstance(bc, str) else None
        except ValueError:
            ip = None
        if ip is None or ip.is_loopback or ip.is_link_local or not (ip.is_private or str(ip) == "255.255.255.255"):
            raise ValueError(f"{key}: broadcast must be 255.255.255.255 or a private LAN IPv4 address")
        out.append({"name": name, "mac": norm, "broadcast": str(ip)})
    return _w6_dump(key, out)


def _v_public_api_contact(key: str, value: str) -> str:
    value = value.strip()
    if value and (len(value) > 100 or not re.fullmatch(r"[\x21-\x7e][\x20-\x7e]*", value) or "(" in value or ")" in value):
        raise ValueError("public_api_contact must be at most 100 printable ASCII characters without parentheses")
    return value


def _v_sqlite_allowed(key: str, value: str) -> str:
    out = []
    for i, raw in enumerate(_w6_list(key, value)):
        real = _w6_abs_path(raw, f"{key} entry {i}")
        if not real.lower().endswith(_W6_DB_EXT):
            raise ValueError(f"{key}: entries must end in {', '.join(_W6_DB_EXT)}")
        _w6_not_hub_owned(real, f"{key} entry {i}")
        if real not in out:
            out.append(real)
    return _w6_dump(key, out)


def _v_git_branches(key: str, value: str) -> str:
    out = []
    for i, raw in enumerate(_w6_list(key, value)):
        if (not isinstance(raw, str) or not _W6_BRANCH.fullmatch(raw) or ".." in raw or raw.endswith(("/", ".lock"))
                or "//" in raw or "@{" in raw):
            raise ValueError(f"{key}: entry {i} must be an exact branch name (no wildcards)")
        if raw not in out:
            out.append(raw)
    return _w6_dump(key, out)


_W6_VALIDATORS = {"hw_toolchains": _v_hw_toolchains, "wol_devices": _v_wol_devices, "public_api_contact": _v_public_api_contact,
                  "sqlite_allowed": _v_sqlite_allowed, "git_write_allow_branches": _v_git_branches}


def _validate(key: str, value: Any) -> Any:
    if key not in SCHEMA:
        raise KeyError(key)
    typ, _default = SCHEMA[key]
    if typ is bool:
        if not isinstance(value, bool):
            raise ValueError(f"{key} must be a boolean")
        return value
    if typ is int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{key} must be an integer")
        lo, hi = _LIMITS.get(key, (-(2**31), 2**31))
        if not lo <= value <= hi:
            raise ValueError(f"{key} must be between {lo} and {hi}")
        return value
    cap = 4000 if key in _LONG_STR else 200
    if not isinstance(value, str) or len(value) > cap:
        raise ValueError(f"{key} must be a string (max {cap} chars)")
    if key == "owner_name":
        value = value.strip()
        if value and not _OWNER_NAME.fullmatch(value):
            raise ValueError("owner_name must be 1-30 letters, spaces, apostrophes, hyphens or periods")
    if key == "hub_display_name":
        value = " ".join(value.split())  # collapses control whitespace; other control characters are refused below
        if len(value) > 40 or any(ord(c) < 32 or 0x7F <= ord(c) <= 0x9F or c in "‪‫‬‭‮⁦⁧⁨⁩" for c in value):
            raise ValueError("hub_display_name must be at most 40 plain characters")
    if key == "personal_learning_paused" and value:
        try:
            datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as e:
            raise ValueError("personal_learning_paused must be an ISO timestamp or empty") from e
    if key in _ENUMS and value not in _ENUMS[key]:
        raise ValueError(f"{key} must be one of {', '.join(_ENUMS[key])}")
    if key in _HHMM and value and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value):
        raise ValueError(f"{key} must be HH:MM or empty")
    if key in _LONG_STR:
        want = dict if key in _JSON_DICT else list
        try:
            if not isinstance(json.loads(value or ("{}" if want is dict else "[]")), want):
                raise ValueError(f"{key} must be a JSON {'object' if want is dict else 'list'}")
        except json.JSONDecodeError as e:
            raise ValueError(f"{key} must be valid JSON: {e.msg}") from e
    if key == "guard_rules":
        from hub.autonomy import rules  # pure: rejects anything that is not an ask/deny/notify rule
        try:
            rules.validate_rules(json.loads(value or "[]"))
        except rules.RuleError as e:
            raise ValueError(f"guard_rules: {e}") from e
    if key == "dev_projects":
        parsed = json.loads(value or "[]")
        if parsed:                                    # lazy: the default "[]" never imports the tool module
            from hub.tools import dev_run
            try:
                value = json.dumps(dev_run.validate_dev_projects(parsed), separators=(",", ":"))
            except dev_run.ProjectError as e:
                raise ValueError(f"dev_projects: {e}") from e
            if len(value) > 4000:
                raise ValueError("dev_projects is too long once normalised (max 4000 chars)")
    if key == "serial_allowed_ports":
        parsed = json.loads(value or "[]")
        if parsed:                                    # lazy: the default "[]" never imports the tool module
            from hub.tools import serial_tools
            try:
                value = json.dumps(serial_tools.validate_serial_ports(parsed), separators=(",", ":"))
            except serial_tools.SerialError as e:
                raise ValueError(f"serial_allowed_ports: {e}") from e
    if key in _W6_VALIDATORS:
        value = _W6_VALIDATORS[key](key, value)
    if key == "autonomy_dial":
        from hub.autonomy import domains  # pure module: rejects unknown domains / levels
        domains.parse_dial(value)
    return value


def get_all() -> dict[str, Any]:
    """All settings with defaults filled in. Never raises on a DB problem."""
    out = {k: default for k, (_t, default) in SCHEMA.items()}
    try:
        with memory._connect() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
    except sqlite3.Error as e:
        # a database nobody has initialised yet (the doctor on a fresh install) is normal, not a warning
        log.log(logging.DEBUG if "no such table" in str(e) else logging.WARNING, "settings read failed, using defaults: %s", e)
        return out
    for row in rows:
        key = row["key"]
        if key not in SCHEMA:
            continue
        try:
            out[key] = _validate(key, json.loads(row["value"]))
        except (json.JSONDecodeError, ValueError, KeyError) as e:
            log.warning("ignoring invalid stored setting %s: %s", key, e)
    return out


def get(key: str) -> Any:
    return get_all()[key]


# Settings that widen what reaches the model, loosen confirmation / execution policy, or switch third-party
# tool bridges. Changing any of them needs the ``admin`` scope (the owner's legacy token has it); every
# caller of update() that takes a client-supplied patch must check admin_keys() (api_auth.require_admin_for).
ADMIN_ONLY = frozenset({
    "allow_autonomous_exec", "labs_enabled", "mcp_enabled", "google_enabled", "context_enabled",
    "screen_titles_in_prompt", "context_clipboard_preview", "quiet_hours",
    "conversation_resume_minutes", "plays_enabled", "proactive_speak",
    "connectors_enabled", "local_only_mode", "connectors_disabled", "connectors_opt_in", "live_ingest_enabled",
    # autonomy v2: anything that raises what IRIS may do alone, resumes it, or widens what it records
    "autonomy_executor_enabled", "autonomy_paused", "autonomy_dial", "bg_episodes_per_day", "bg_gpu_s_per_day", "trigger_fires_per_day",
    "bg_tokens_per_day", "bg_actions_per_day", "approval_exec_window_s", "approval_park_h", "undo_window_min",
    "quarantine_days", "breaker_repeat_per_h", "supervisor_restarts_per_day",
    "file_watch_dirs", "eval_corpus_consent", "guard_rules",
    "open_loops_enabled", "selfcheck_enabled", "selfcheck_recovery_enabled", "selfeval_enabled", "selfeval_sample_pct",
    "proactive_cards_per_day", "proactive_interrupts_per_day", "proactive_speech_per_day",  # review S3: the owner-visible volume caps
    "serial_allowed_ports",  # W4-e: which serial ports the serial tools may open; a wrong entry lets the model talk to hardware
    "plan_card_enabled",  # P01c: widens what one approval covers
    "rolling_summary_enabled",  # SA-BR06 F5: feeds derived text to the model (and the web_fetch host policy); owner only, default off
    "memory_upkeep_enabled", "memory_upkeep_dry_run", "memory_upkeep_max_changes", "memory_upkeep_min_age_days",  # ME-04
    "semantic_memory_enabled",  # SA-ME01 F2: vector-only recall widens what reaches the prompt; loads a model, starts the backfill
    "dev_projects",  # W4-b: which programs run_tests / lint_run may execute; a wrong entry is arbitrary code execution
    "retention_backups",  # V1-15: lowering it deletes old backups on the next daily run
    "ollama_auto_restart",  # R4-F L5: a client-scope token must not be able to switch self-heal off or on
    # Tool Forge (FG-I2): nothing but the owner may turn the forge on, raise the tier it honours or widen its budgets
    "forge_enabled", "forge_max_tier", "forge_sandbox_s_per_day", "forge_drafts_per_day", "forge_test_runs_per_day",
    "forge_proposals_per_day", "forge_proposals_enabled",
    # PM-02 personal model: what IRIS may record about the owner and put in the prompt (INV-1: never read by risk/gate)
    "personal_model_enabled", "personal_learning_enabled", "personal_voice_learning", "personal_card_enabled", "personal_observe_enabled", "personal_style_autoapply", "personal_proactive_enabled", "personal_cat_health", "personal_cat_religion", "personal_cat_politics", "personal_cat_sexuality", "personal_cat_immigration", "personal_cat_finances", "personal_cat_minors", "personal_cat_location", "personal_retention_days",
    # Wave 6 foundation: programs the toolchain runner may start, wake-on-LAN targets, files a sqlite tool may open, branches git_write may commit on
    "hw_toolchains", "wol_devices", "public_api_contact", "sqlite_allowed", "git_write_allow_branches",
})


# SA-AUT3 F7 (append-only): the follow-up switch is owner-only like open_loops_enabled (the docs always said so)
ADMIN_ONLY = ADMIN_ONLY | frozenset({"followups_enabled"})


def _later_pause(patch: dict) -> bool:
    """SA-PM1 M5: a client-scope token may only EXTEND a learning pause (a later ISO time than the stored one). Clearing it,
    or moving it earlier, resumes learning the owner paused and needs the admin scope. Unreadable input or any error means
    admin (fail closed)."""
    from datetime import datetime, timezone
    raw = patch.get("personal_learning_paused")
    if not isinstance(raw, str) or not raw:
        return False
    try:
        new = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        new = new if new.tzinfo else new.replace(tzinfo=timezone.utc)
        stored = str(get_all().get("personal_learning_paused") or "")
        if not stored:
            return True
        old = datetime.fromisoformat(stored.replace("Z", "+00:00"))
        old = old if old.tzinfo else old.replace(tzinfo=timezone.utc)
        return new > old
    except (ValueError, TypeError, OverflowError):
        return False
    except Exception:  # noqa: BLE001 - cannot read the stored value: not provably an extension
        return False


def admin_keys(patch: dict) -> set[str]:
    out = set(ADMIN_ONLY & set(patch))
    if "personal_learning_paused" in patch and not _later_pause(patch):
        out.add("personal_learning_paused")
    return out


def update(patch: dict[str, Any]) -> dict[str, Any]:
    """Validate and persist ``patch``; all-or-nothing. Raises KeyError/ValueError."""
    clean = {k: _validate(k, v) for k, v in patch.items()}
    with memory._connect() as conn:
        for k, v in clean.items():
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (k, json.dumps(v)),
            )
    return get_all()
