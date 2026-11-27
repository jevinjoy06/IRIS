# Connections UI, approval previews and proactive signals

Framework contract: `hub/connectors/{base,manifest,registry}.py` and
`hub/api_connectors.py`.

## Where things are

| Piece | Files |
|---|---|
| Connections view (Command Center, nav "Connections") | `clients/laptop/src/views/ConnectionsView.jsx`, `ConnectionsCard.jsx`, `ConnectionsFlow.jsx` |
| Compact entry in Settings | `views/ConnectionsSummary.jsx` (opens the view) |
| Presentation logic (pure, unit tested) | `src/lib/connectors.js`, `test/connectors.test.mjs` |
| Approval previews for connector writes | `src/lib/preview.js`, `src/components/ConnectorPreview.jsx`, wired into `ConfirmCard` and `ProactiveCard` |
| Mock hub | `mock-hub/connectors.js` (scenarios below) |
| Playwright | `e2e/ui/connections.spec.mjs` (run by `npm run e2e:ui`) |
| Proactive | `hub/proactive/connectors_signals.py`, `tests/test_proactive_connectors.py` |

## The Connections view

One card per connector the hub lists, ordered Google, Microsoft 365, GitHub, then others; then two cards the view
builds itself: **MCP servers** (from `/api/mcp`, with a link to the server list in Settings) and **Web search**
(Tavily egress, blocked by local-only mode).

Each connector card shows:

- status chip: Connected, Connected (slow), Connecting, Needs reconnect, Not connected, Disabled, Blocked by local-only mode.
  Hub `state` maps as: `healthy`/`expiring_soon` to connected, `degraded`, `connecting`, `needs_reconnect`, `disconnected`, `disabled`, `blocked`.
- the account, "last worked" time, last error plus a fix hint, and a warning in the last two days before a sign-in expires.
- **Where your data goes**: the hub's own `egress_text` (falls back to the manifest disclosure) and, for cloud
  connectors, the statement that the model runs locally.
- **What IRIS can do here**: per capability a Read and a Write switch, and a **Read-only** master switch (all writes off).
  Turning a write on that the provider has not granted opens Connect with "allow changes" (incremental consent).
- Connect / Reconnect / Disconnect (inline confirm), Test connection, and an Enable switch (kill switch for that connector).
- **Tools and when they ask**: per tool `read`/`write` and `auto`/`asks`/`never`. A policy can only be made stricter
  from here (the dropdown offers the current value and stricter ones); loosening only happens through Autonomy grants.
- **Recent activity** from `/api/connectors/audit`.

**Local-only mode** is a switch at the top. Turning it on opens a confirm that lists what stops (calendar/mail/task
signals, web search and fetch, cloud connector tools; and which connectors are in use right now) and what keeps working.
Cloud connector cards turn red ("Blocked by local-only mode") and Connect is disabled.

### Connect dialog

Accessible modal (focus moves in and stays, Esc closes, focus returns to the button that opened it).

1. **Acknowledge** the egress disclosure (cloud connectors; sent to the hub as `acknowledged_egress: true`).
2. Flow from `ConnectStart.flow`:
   - `device`: big code, link, Copy code / Copy link / Open link, spinner, expiry countdown (`role="timer"`), polls `connect/finish` every `interval` seconds.
   - `loopback`: Open sign-in page (new tab, `noopener`), waiting state, countdown, polls `connect/finish`.
   - `paste_url`: steps, a box for the address of the dead `127.0.0.1` page. Validated before submit: must parse, be http(s) on loopback, carry `code` (or `error`), and its `state` must match the one from start. Never sent if invalid.
   - `api_key`: masked field; the key is never shown again.
3. Error states with a title, what happened and what to do: consent required, admin approval needed, expired, denied,
   state mismatch, hub unreachable, blocked by local-only mode, and a generic one. The hub reports failures as plain
   messages (`{error: "..."}`); the UI recognises these by meaning (`inferCode`) and also accepts `{error: {code, message}}`.

## Contract the UI relies on

Implemented by CONNECTOR-CORE today (matches `hub/api_connectors.py`):

| Call | Used for |
|---|---|
| `GET /api/connectors` | `{local_only, connectors: [describe()]}`; per connector `state`, `blocked_reason`, `account`, `capabilities` (manifest), `capabilities_granted`, `write_capabilities`, `egress_text`, `health.last_ok`, `last_error`, `tools [{name, cap, risk}]` |
| `PATCH /api/connectors` `{local_only: bool}` | the local-only switch |
| `PATCH /api/connectors/{id}` `{enabled: bool}` | Enable switch |
| `POST /api/connectors/{id}/connect/start` `{write, acknowledged_egress}` | start; returns `ConnectStart.to_public()` |
| `POST /api/connectors/{id}/connect/finish` `{state, redirect_url?, api_key?}` | poll or complete; 202 `{pending: true}` while waiting |
| `POST /api/connectors/{id}/disconnect` | disconnect |
| `GET /api/connectors/audit?limit=` | recent activity (`ts` in unix seconds) |

**Needs from CONNECTOR-CORE (the UI degrades to "This hub version cannot change that yet" on a 422 until then):**

- `PATCH /api/connectors/{id}` also accepting `{capabilities: {<name>: {read?: bool, write?: bool}}}` (per-capability switches and the
  Read-only master switch) and `{tools: {<tool>: "auto"|"ask"|"never"}}` (tighten only). Optionally per-capability booleans
  `read`/`write`/`write_granted` in `describe()` so a granted-but-switched-off write can be told from a not-granted one.
- `POST /api/connectors/{id}/test` returning `{ok, detail}` (else the button reports "No problems reported" from status).

## Approval cards for connector writes

`confirm_required` may carry `tool` and a structured `preview`; without `preview`, the first JSON object in `command`
(`google_create_event {"summary": ...}` or bare JSON) is used when the tool name looks like a calendar, mail or document tool.

| kind | shown |
|---|---|
| `calendar` | event, when (start to end in the viewer's time zone, with the zone abbreviation), where, "Invites N people" with the list, description, and a warning that invitations go out |
| `email` | to / cc / bcc, subject, attachments, message, "sent as you and cannot be unsent" (drafts: no warning) |
| `doc` | document, change (add to the end / replace / create), text to write, overwrite warning for replace |

Safety rules kept from the existing card:

- the preview is an extra layer; the **exact arguments box ("Full command") stays on the card**, labelled "Exact arguments sent";
- Allow / Y / T stay disabled until **both** the preview body and the exact arguments have been scrolled to the end (or expanded);
  Deny is never gated; Y has the same 700 ms arming delay;
- hidden, bidi and zero-width characters in any field are shown as `\u{XXXX}` markers with a count;
- everything is rendered through React text nodes, never as HTML.

Wire shape (example): `{"type":"confirm_required","request_id":"...","tool":"google_send_mail","risk":"outbound","command":"<args>",
"preview":{"kind":"email","account":"me@example.com","to":["a@b.c"],"subject":"...","body":"..."}}`.
Recognised keys: calendar `title|summary`, `start|end` (ISO, date-only for all-day, or Google `{dateTime}`), `attendees`, `location`,
`description`; email `to|cc|bcc|subject|body|attachments`; doc `title|document`, `mode`, `text|body`.

## Mock hub scenarios

`POST /__mock/connectors?name=default|expired|degraded|disabled|writes|all_connected|empty|missing`,
`POST /__mock/connect_mode?id=&flow=device|loopback|paste_url|api_key&outcome=ok|consent_required|admin_approval_required|expired|denied&expires=`,
`POST /__mock/confirm_connector?kind=calendar|email|doc|long_email|json_command`. `PATCH /api/connectors {local_only}` works as on the hub.

## Proactive: connector events into signals

`hub/proactive/connectors_signals.py`. The registry polls connectors and publishes raw signals (top-level `connector` key);
`ProactiveRuntime._ingest` routes those through `ConnectorSignals` (kinds it knows: `calendar`, `email`, `task`, `github`;
anything else passes to the policy untouched). The same class accepts `Event` objects or the explicit event contract in its docstring.

Pipeline per event: sanitise and cap text, dedupe (a moved meeting is a new variant, TTL 36 h, persisted in `state_path`),
first poll of a connector is a silent baseline for mail/task/GitHub/changes (still in the briefing), quiet mode and quiet hours hold
(released when still relevant, dropped when stale), busy deferral for non-urgent signals while a task runs, 6/hour overall and
3/hour per connector (the excess is folded into the briefing, counted in `decisions`). Every signal is `data.untrusted = true`
(so the policy never auto-runs an `act` from it) and carries `data.why`; the policy copies it to the card as `why`.

Rules: meeting heads-up 15 minutes ahead (warn); event moved/cancelled/added in the next 24 h; important mail (info, warn when
urgent); task due within 2 h or overdue (warn); GitHub review requests and CI failures (warn), other notifications (info).

**Briefing**: `ConnectorSignals.build_briefing("morning"|"evening")` returns sections (On today / Tomorrow, Due, Unanswered important
mail, GitHub), a `spoken` string and a `why`. `tick()` delivers one card per day per kind (after 07:00 and after 18:00, never in quiet
hours, skipped when empty). `deliver(briefing, mode="card"|"speak"|"both")` uses an injected `speak_fn`. `GET /api/proactive/briefing?kind=`
returns the current briefing for a client or the voice layer.
