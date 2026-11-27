# Connectors

Third-party integrations (Google, Microsoft, GitHub, Canvas, notes...) share one framework in `hub/connectors/`.

## Writing a connector

Create `hub/connectors/<name>/__init__.py` exposing `connectors() -> list[Connector]`. Discovery imports it at hub start;
a broken package is logged and skipped.

```python
from hub.connectors.base import Connector, CallContext
from hub.connectors.manifest import Manifest, Capability, ToolSpec, Egress, Limits

MANIFEST = Manifest(
    id="gcal", name="Google Calendar", provider="gcal", auth="oauth_loopback",
    capabilities=(Capability("calendar", "Calendar", scopes_read=(...,), scopes_write=(...,)),),
    tools=(ToolSpec("gcal_list_events", "...", cap="read"),               # read => auto
           ToolSpec("gcal_create_event", "...", cap="write")),            # write => ask
    egress=Egress("cloud", "event ids, time ranges; on write: the fields you approved."),
    taint="private", limits=Limits(calls_per_minute=60, burst=10, daily_writes=20), poll_interval_s=180)
```

Rules enforced by the manifest and registry:

* Tool names are `<provider>_<verb>`. A tool that collides with a built-in, an `mcp__` tool or another connector's tool is rejected
  (listed under `rejected_tools` in `GET /api/connectors`); a connector can never shadow or reclassify a built-in.
* `risk`: `auto` (reads only; free even under taint, results still taint), `ask` (default for writes and anything unknown: a
  confirmation card), `never` (never offered, never run). A write cannot be `auto`. `ToolSpec.assess(args)` may only raise the risk.
* Cloud connectors must carry a human-readable data-egress disclosure (shown on Connect and on the card).
* Results are sanitised (control/bidi characters, 4000-char strings), redacted for stored secrets, and marked untrusted with the
  manifest's `taint` source (`private` strict, `web`/`file` low). A connector cannot forge or clear those flags.
* Every call goes through `Registry.call`: kill switch, enable, local-only, `never`, reconnect state, rate limit / daily cap,
  then the connector, then audit + health. Raise `NeedsReconnect`, `RateLimited(retry_after)`, `Unavailable`, `ConnectorError`.
* `status()` returns `{connected, account, scopes, capabilities, write_capabilities}`; the registry caches it for tool listing and
  the capabilities line ("connected: Google (calendar read/write)").
* `poll()` returns `Event`s; the registry loop turns them into sanitised, taint-labelled `signals` payloads on the event bus.

## Secrets

`hub.connectors.secrets`: `get / set / delete(connector_id, key)`, `get_json / set_json`. Windows Credential Manager first
(values over about 2.4 KB go to a DPAPI-encrypted file under `hub/secrets/`, owner-only ACL); other OSes use `keyring` or a 0600
file (doctor warns). Stored values are registered with `hub.logs` so they are redacted in every sink. Under pytest the backend is
in memory. `hub/google/token.json` is migrated into the store at hub start and replaced by a stub; `GoogleClient` reads the store
when it sees the stub.

## Local-only mode (default-deny)

Setting `local_only_mode` / env `IRIS_LOCAL_ONLY=1`. `egress.blocked_tool_message()` runs first in `async_dispatch` and when
tools are listed: a tool is allowed only if its egress class is `local`. Built-ins are classified in `egress.BUILTIN_EGRESS`
(`local | cloud | network-opens`; a test fails for an unclassified tool), connector tools use their manifest, MCP tools are cloud
unless the server is stdio with `"egress": "local"` in `hub/mcp.json`; remote MCP servers are not connected while the mode is on.
Anything unknown is treated as cloud. Limit: `execute_command` / `run_python` are `local` (IRIS sends nothing itself) but an approved
command can reach the network.

## REST (`hub/api_connectors.py`)

`GET /api/connectors`; `GET /api/connectors/audit`; admin only: `PATCH /api/connectors` (`{enabled, local_only}`),
`PATCH /api/connectors/{id}` (`{enabled}`), `POST /{id}/connect/start` (cloud connectors need `{"acknowledged_egress": true}`),
`POST /{id}/connect/finish` (device poll, pasted redirect URL, API key; `202` while pending), `POST /{id}/disconnect`.
Settings `connectors_enabled`, `local_only_mode`, `connectors_disabled`, `connectors_opt_in` are admin-only.
`Registry.OPT_IN_ONLY` (currently `grades`) lists connectors that are OFF until the owner enables them: `disabled_ids()` is the
deny-list plus every opt-in-only id not in `connectors_opt_in`. The contacts tools (Google, Microsoft) share a persisted search budget
(`hub/connectors/contacts_budget.py`: 8 per task, 30 per hour, 100 per day, and no run of distinct 1 to 3 character queries).

## Testing

`tests/fakes/oauth_provider.py` (`FakeProvider`: device code, refresh/rotation, revocation, expiry, 429, 5xx, PKCE loopback, an
`/api/items` list for injection payloads; in-process or on a real port) and `tests/fakes/connector.py` (`make_stub`). Helpers for
flows: `hub.connectors.oauth_client`; refresh with backoff: `hub.connectors.health.refresh_with_backoff`.

## Cards, logs and standing permissions

Override on your `Connector`: `summarize(tool, args)` (the LIVE confirmation card: show the whole payload a person must review),
`log_summary(tool, args)` (every persisted sink: no bodies, no PII) and `loggable_args(tool, args)` (activity and audit records).
The defaults show full JSON on the card and only argument names and sizes in logs. `ToolSpec.assess(args)` returns `None` for "no
opinion" (the manifest default applies: writes ask) or `(level, reason)`, which is honoured as is; `("none", "")` is a standing
permission the connector grants itself (for example a user-chosen inbox folder).

## Settings forms (`config_schema`)

Declare `ConfigField(name, label, type, required, help, default)` entries in the manifest; types: `string`, `path`, `bool`, `int`,
`list` (of strings), `json` (object or list), `secret`. `GET /api/connectors/{id}/config` returns `{schema, values}`; `secret` fields
come back only as `{"configured": bool}`. `PUT` (admin) takes `{"values": {...}, "clear": ["secret_field"]}`; an empty secret leaves the
stored one unchanged. Secrets go to the SecretStore (`cfg_<name>`), the rest to the `connector_config` table. Connector code reads
them with `hub.connectors.configstore.get_value(manifest, name)` / `get_secret(manifest, name)`, and is told about saves through
`Connector.on_config_changed()`. Validation errors are `422` and never echo values.
