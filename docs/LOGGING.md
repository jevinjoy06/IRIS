# IRIS logging: what is recorded, and how to read it

Everything stays on the hub machine. Nothing here is sent anywhere.

## What is recorded where

| What | Where | Notes |
| --- | --- | --- |
| Messages (you, IRIS) and every tool result | SQLite `hub/iris.db`, table `turns` (`role` = user / assistant / tool, `tool_name`, full `content`) | The source of truth for transcripts |
| Conversations | table `sessions` (label, status, summary, timestamps) | One per connection; a new one starts after "goodbye" |
| What the agent did | table `activity` (`task_started`, `plan`, `step_started`, `step_result`, `thought`, `task_finished` / `task_failed`, `proactive`; plus `confirmation_requested` / `confirmation_resolved` when the hub emits them) | `session_id` links a row to its conversation (added by an automatic migration; older rows are matched by time) |
| How a turn was served | `activity` rows of kind `thought` whose `data.turn_meta` holds `triage` (reply or task) and `served_by` (model) | Not shown in the live feed |
| Permission prompts | `activity` rows (`data.confirmation` or the `confirmation_*` kinds) | Asked, approved, declined, timed out, auto-approved by scope |
| Operational log lines | `hub.log` (rotating, 5 MB x 3) | One line per event, see below |

`hub.log` location: `%LOCALAPPDATA%\IRIS\logs\hub.log` on Windows, `~/.local/state/iris/logs/hub.log` elsewhere.
Override the folder with `IRIS_LOG_DIR`, the level with `IRIS_LOG_LEVEL` (default `INFO`). The console output is unchanged.
`npm run dev` prints the path in its banner; `python -m hub doctor` checks the folder is writable, shows the file size and row counts.

### hub.log lines

```
turn.start    session=bfb54874 turn=2 triage=task chars=52 device=laptop
task.start    session=bfb54874 task=8699c5e1 source=user goal="What are my CPU usage ..."
tool.call     session=bfb54874 task=8699c5e1 tool=system_info ok=True duration_s=1.04
confirm.asked tool=execute_command risk=destructive
confirm.answered tool=execute_command answer=declined waited_s=8.1
task.finish   session=bfb54874 task=fb2cb583 outcome=declined steps=1 duration_s=10.1 served_by=gpt-oss:20b
turn.finish   session=bfb54874 turn=3 outcome=ok duration_s=14.26
conn.open / conn.register / conn.close, auth.fail (peer only), model.note (retry / fallback / stalls), proactive.decision
oauth.device_request / device_decision / grant_created / grant_revoked / refresh_reuse / device_code_reuse (ids and device names only; see docs/AUTH.md)
```

Tool arguments are NOT logged unless you set `IRIS_LOG_TOOL_ARGS=1` (then truncated and redacted). Streaming tokens are never logged.
The token never appears: bearer headers, `token=` values, the configured `IRIS_TOKEN` and long secret-looking strings are masked.

## Reading it, three ways

### 1. The log view (Command Center, Advanced, "Models & access", "Activity" tab; owner sign-in)

Left: conversations (search, outcome dots, counts, permission prompts). Right: the transcript as a timeline. Your messages and IRIS's
are bubbles; tool calls are one-liners (`execute_command · failed · 30.0 s timeout`) that expand to arguments and the result
(large results are previews with "Load full result"). Failed steps, declines, retries, model fallbacks and permission prompts are flagged.
Chips: Messages, + Tools, + Thoughts, Permission prompts, Errors only. "Live" follows the newest conversation. Copy as markdown, Download .md / .json.
If the hub is older and has no `/api/log`, the view says so instead of failing.

REST (token required): `GET /api/log/sessions?limit&offset&q`, `/api/log/sessions/{id|last}?full=`, `/api/log/search?q=`,
`/api/log/tail?since_id=`, `/api/log/turns/{turn_id}`, `/api/log/export/{id}?format=md|json`.

### 2. The CLI (works with the hub down; reads SQLite read-only)

```bash
python -m hub log --follow                     # tail hub.log
python -m hub log --sessions                   # list; --limit N
python -m hub log --session last               # or an id / first 8 characters; --full for untruncated results
python -m hub log --export last --format md -o chat.md      # or --format json
python -m hub log --search "desktop"
python -m hub log --purge --older-than 30d             # dry run: shows what would go
python -m hub log --purge --older-than 30d --apply     # asks you to type "yes", then deletes
```

`--db PATH` and `--log PATH` override the files. Output is safe on cp1252 consoles.

### 3. Raw SQLite

```bash
sqlite3 -readonly hub/iris.db
```

```sql
-- latest conversations
SELECT session_id, label, status, last_active_at FROM sessions ORDER BY last_active_at DESC LIMIT 10;
-- one conversation, in order
SELECT id, created_at, role, tool_name, substr(content,1,120) FROM turns WHERE session_id = '<id>' ORDER BY id;
-- what the agent did in it
SELECT ts, kind, tool, ok, title FROM activity WHERE session_id = '<id>' ORDER BY ts;
-- every failed tool call this week
SELECT ts, tool, title, detail FROM activity WHERE kind = 'step_result' AND ok = 0 AND ts > date('now','-7 day') ORDER BY ts DESC;
-- how tasks ended
SELECT json_extract(data,'$.outcome') AS outcome, count(*) FROM activity WHERE kind IN ('task_finished','task_failed') GROUP BY 1;
-- which model answered
SELECT json_extract(data,'$.model') AS model, count(*) FROM activity WHERE kind = 'task_finished' GROUP BY 1;
```

## Privacy

Transcripts are local files and may contain anything you said or IRIS read (file contents, clipboard, e-mail text).
Exports and the REST API mask tokens and long secret-looking strings, but they cannot recognise every sensitive thing,
so read an export before sharing it. Text that came from outside (web pages, e-mail, window titles, tool output) is treated as untrusted:
terminal escape sequences, control and bidi characters are replaced by visible markers (`[esc]`, `\x1b`), so the CLI, the log file and exports cannot be
used to clear your screen, retitle your window or forge log lines.

## Clearing it

`python -m hub log --purge --older-than 30d` shows what would be deleted (dry run). Add `--apply` to delete; it asks for confirmation
(`--yes` skips the prompt). It removes whole conversations (turns, session rows and their activity) and any older activity.
To clear `hub.log`, stop the hub and delete `hub.log*` in the log folder. To remove everything, stop the hub and delete `hub/iris.db`
(this also deletes your memory facts).
