# IRIS client UI (clients/laptop)

Two modes: **Ambient** (orb, caption, step ribbon, approval and proactive cards) and the **Command Center**
(sidebar + views). Switch with `Ctrl+Space` or the window-bar button. Settings > "Open in" chooses the start mode.

## Views
The sidebar is defined in `clients/laptop/src/lib/nav.js`. A place can hold several views as tabs.

| Group | Place | Tabs and contents |
|---|---|---|
| Always shown | Today | Today; What IRIS noticed (proactive cards: grouped, snooze 1 h, "why am I seeing this?") |
| Always shown | Ask | Conversations (search, pin, export md/json, per-message copy / retry / edit and resend) |
| Always shown | Needs you | The approval queue |
| Always shown | Tasks | Tasks (filter by word and outcome); Goals |
| Always shown | Memory | What IRIS knows (edit, forget); Captured; Privacy |
| Always shown | Connections | Connected accounts |
| More: Automations | Scheduled | Upcoming; Routines; Skills; Watches; Automations |
| More: Automations | Home & devices | Devices; Health |
| More: Feeds and school | Live | Live; Live feeds |
| More: Feeds and school | School (only with course data) | Assignments; Courses; Flashcards |
| More: Feeds and school | Mail (only with a mail account) | Mail |
| More: Safety | Permissions | Opens Settings at Autonomy |
| Advanced | Tool Workshop (Labs, owner) | Forged tools |
| Advanced | Health (owner) | Hub system telemetry |
| Advanced | Models & access (owner) | Models (shows a stalled or degraded Ollama with the hub's fix text); Activity (the log) |
| Bottom | Settings | Settings; Help; About |

Features behind **Labs** stay hidden until it is on: Live and Live feeds, Routines, School, the MCP settings section and
the Tool Workshop. The command palette lists the places and tabs, and old view names such as "Log" or "Proactive" still
find them. Settings is grouped into General, Connection and access, Permissions (Autonomy) and Advanced (vocabulary,
Labs).

## Shortcuts
| Key | Does |
|---|---|
| Ctrl+Space | Ambient / Command Center |
| Ctrl+K | Command palette (jump to views; search tasks, conversations, memory, settings; run actions) |
| / or just typing | Open the message box |
| Esc | Close the box or palette; with nothing open, stop what IRIS is doing |
| Y / T / N / Esc | On an approval card: allow once / allow for this task / deny. The card takes focus when it appears; Y and T are ignored for 700 ms and while a long command is unreviewed |

Palette actions: new conversation, switch mode, quiet mode, show hub and Ollama status, toggle theme,
reconnect, stop, copy the Ollama restart command (only when degraded), purge test logs (LIVE-TEST
conversations, asks first, uses `DELETE /api/conversations/:id`).

## Status strip
Window bar pill: hub connection, Ollama health (`/status` -> `ollama.status`), model, devices online, GPU busy
(`/api/system`), unread proactive count. Click for the popover (full detail, the hub's restart command with Copy).
A degraded Ollama also raises a banner. Polled every 10 s while connected (store `health`).

## Onboarding checklist
"Getting started" card on empty states (fresh Ambient thread, empty Tasks): connect another device, voice,
Google, try a prompt. Driven by `/api/doctor`, `/api/google/status` and the device list. Hide persists.

## Theme and text size
`Settings > Theme` (System / Dark / Light) and `Text size`. Colours are CSS variables in `src/index.css`; the
light palette keeps AA contrast (e2e checks headings and muted text). The orb sits on a dark disc in light mode.

## Autonomy (experimental)
Settings > Autonomy: live hub state (`GET /api/autonomy/state`). Dial per domain (L0-L3; deleting, sending, spending and home security capped at L2; arrow keys move the dial), standing permissions (Revoke), pause/resume all, and the audit log (recent entries, "Verify log integrity"). Writes need the admin scope; a refusal is shown in plain words and the control snaps back. Audit text is shown as inert plain text.

## Goals (experimental)
Command Center > Tasks > Goals, six tabs. **Goals**: status, budgets used (episodes, steps, actions, tokens, GPU s), Pause / Resume / Cancel, evidence and notes, "Why did you do that?" and "Undo last action" where the hub offers them. **Approvals**: each pending call with its exact tool, arguments and frozen-args hash; always-confirm risks (send, delete, spend, home security) are marked; there is no approve-all, and an approval or goal that came from untrusted content cannot be approved in one tap (type the hash tail or goal token). **Digest**: evening and morning, five sections, Undo inside its window. **Memory review**: quarantined facts with source and confidence, Keep or Discard. **Automations**: proposed vs enabled rules; enabling always needs the exact rule name typed. **Watches**: recurring checks. Untrusted text is shown as inert plain text (no links, no markdown). Write controls are hidden when the device is not admin (learned from an admin-only read and any 403; the hub still enforces). Settings > Autonomy keeps the background-goals on/off switch with its warning. With a hub that lacks `GET /api/digest/latest`, `GET /api/explain` or `POST /api/undo`, the UI hides the control or says so. Tests: test/refresh-ui.test.mjs, e2e flow 10-goals-refresh.

## Drag and drop
Drop a file on the window: small text files are inlined into the message box, others are referenced by name.
UI-only; `src/lib/attach.js` has the TODO for a hub attachment frame (images need it).

## Tests
- `npm test` unit tests (pure logic under `src/lib`).
- `npm run e2e:ui` builds, then runs every flow in `e2e/ui/flows/*.mjs` in Chromium against the mock hub
  (own ports 7941/5941, never the live hub). `npm run e2e:ui:quick` skips the build; pass a name filter:
  `node e2e/ui/run.mjs palette`. Results go to `e2e/ui/last-run.json`.
  Set `CHROME_PATH` if Chrome is not in a standard location.

## Mock hub (`npm run mock`, `mock-hub/`)
Scenarios: `POST /__mock/scenario?name=ok|ollama_down|model_missing|google_off|google_expired|no_voice`,
`/__mock/ollama?state=ok|degraded|stalled`, `/__mock/fail?path=/api/tasks&mode=500|401|403|404|timeout`
(no path clears), `/__mock/big?n=500`, `/__mock/proactive?level=&title=&reason=`, `/__mock/confirm_task`,
`/__mock/confirm_long`, `/__mock/resolve_confirm?id=`, `/__mock/device_request?code=&name=`,
`/__mock/outcome?kind=`, `/__mock/reset`. It also serves `/status`, `/api/doctor`, facts CRUD and
conversation delete/get.
