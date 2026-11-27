# MCP integrations

IRIS can connect to any [Model Context Protocol](https://modelcontextprotocol.io) server and use its tools. Servers are listed in `hub/mcp.json` (gitignored; start from `hub/mcp.json.example`). The hub connects in the background at startup; a slow or broken server never blocks the hub or other servers. Status, tools and toggles live in the Command Center under Settings > Integrations (MCP). `python -m hub doctor` has an MCP section.

## Config

```json
{"servers": {"name": {
  "command": "npx", "args": ["-y", "pkg", "${SOME_ENV}"], "env": {"TOKEN": "${MY_TOKEN}"},
  "url": "https://host/mcp", "headers": {"Authorization": "Bearer ${MY_TOKEN}"}, "transport": "http|sse",
  "enabled": true,
  "trust": "untrusted | trusted-readonly",
  "tools": {"allow": [], "deny": [], "readonly": []},
  "connect_timeout": 30, "call_timeout": 30, "max_result_chars": 6000}}}
```

Use `command` (stdio) or `url` (streamable HTTP; `"transport": "sse"` for legacy SSE). `${VAR}` in `args`, `env` and `headers` is resolved from the hub's process environment at connect time; a missing variable fails that server with a clear message. Never put secrets in the file. Logs (`iris.mcp` in hub.log, and the activity feed) show the command with the `${VAR}` placeholders, never the resolved values.

Tools appear to the agent as `mcp__<server>__<tool>`. `tools.allow` (if non-empty) limits which tools are offered, `tools.deny` hides tools entirely, `tools.readonly` marks tools you assert are read-only.

## Trust model

- **Every MCP tool asks for confirmation** unless you list it in `tools.readonly`. Unknown, offline or denied tools always ask. The card shows the server, the tool and the arguments; long values and extra arguments are marked as truncated and the full payload is written to the activity log before you are asked.
- **Everything an MCP server says is untrusted third-party text.** Tool results taint the session like web pages and email do (strict level), so later exec/write/network tools ask too. Merely calling a tool of an untrusted server taints the task immediately, because its description already influenced the model. Descriptions and schemas are scrubbed (control chars, markup, odd property names, free-text keywords) and wrapped as untrusted data.
- **`trusted-readonly` is the only loosening**: results of a tool that is BOTH in `tools.allow` of a `trusted-readonly` server get the low (web-level) taint instead of strict. It never removes the confirmation for non-readonly tools. A readonly tool still asks if the task is already tainted or unattended.

Kill switch: setting `mcp_enabled` (the toggle in Settings) or environment `IRIS_MCP=0`.

## Examples

### 1. Filesystem (readonly-safe for the read tools)

Gives IRIS access to one folder only. Reads are marked readonly; writes still ask.

```json
"files": {
  "command": "npx",
  "args": ["-y", "@modelcontextprotocol/server-filesystem", "C:/Users/you/Documents/mcp-sandbox"],
  "tools": {"readonly": ["read_text_file", "list_directory", "search_files", "get_file_info"],
            "deny": ["move_file"]}
}
```

Needs Node.js (`npx`). Tool names vary by server version; the Settings list shows the real ones.

### 2. GitHub (NOT readonly-safe: leave everything asking)

```json
"github": {
  "url": "https://api.githubcopilot.com/mcp/",
  "headers": {"Authorization": "Bearer ${GITHUB_MCP_TOKEN}"},
  "tools": {"deny": ["delete_repository"]}
}
```

Set `GITHUB_MCP_TOKEN` (a fine-grained token with the least access you need) in the environment the hub starts from. Issue text and PR bodies are attacker-writable, which is exactly why results are strictly tainted. Do not mark write tools readonly.

### 3. Fetch + memory (fetch is readonly-safe on a trusted-readonly server)

```json
"fetch": {
  "command": "uvx", "args": ["mcp-server-fetch"],
  "trust": "trusted-readonly",
  "tools": {"allow": ["fetch"], "readonly": ["fetch"]}
},
"memory": {
  "command": "npx", "args": ["-y", "@modelcontextprotocol/server-memory"]
}
```

`fetch` reads web pages (web-level taint, no prompt). The `memory` server writes a knowledge graph, so it keeps asking. Needs `uv` for `uvx`.

## Operations

- REST (auth required): `GET /api/mcp`, `PATCH /api/mcp` `{"enabled": bool}`, `POST /api/mcp/{name}/reconnect`, `PATCH /api/mcp/{name}` `{"enabled": bool}` (persisted atomically to mcp.json).
- Failed servers reconnect with exponential backoff (2s up to 5min). Dead links are detected by call failures and periodic pings.
- Prompts and resources are listed (counts shown) but not exposed to the model.
- Tests: `tests/test_mcp.py` with the local server `tests/mcp_echo_server.py`.
