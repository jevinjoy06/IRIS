# IRIS client (laptop / any device)

Electron + React client for the IRIS hub. Runs on any machine; `hub_url` in
`config.json` points at `ws://localhost:7865/ws` (same machine as the hub) or the
hub's Tailscale/LAN address. Copy `config.json.template` to `config.json` (gitignored)
and set `hub_url`, `hub_token` (the hub's `IRIS_TOKEN`) and optionally `device_name`.

```
npm install
npm run dev     # Vite + Electron
npm run build   # production bundle
```

## Modes

**Ambient** (default): a compact window built around the orb. The orb's motion and
colour encode state: idle (slow blue drift), listening (mint, breathing, ripples),
thinking (violet, fast spin, orbiting comet), acting (amber, spinning spokes),
speaking (ice-white, pulses with the voice), needs-you (coral double-beat). Below it:
one caption line (IRIS's words once audible, otherwise your last utterance), a live
ribbon of the current task's steps resolving to a check or a cross, inline
Approve/Deny for risky actions (risk, reason, device), and proactive cards that slide
in with their reason and action buttons. Info cards dismiss themselves.

**Command Center**: a sidebar with Today, Ask, Needs you (the approval queue), Tasks
(with Goals), Memory (with Captured and Privacy) and Connections; a **More** group
(Scheduled, Home & devices, Live, School, Mail, Permissions); an **Advanced** group
(Tool Workshop, hub Health, Models and activity log); and Settings (with Help and
About). Some places appear only with data, the owner sign-in or Labs; see
[docs/UI.md](../../docs/UI.md). Endpoints the hub does not have yet show an empty state,
never an error.

## Hotkeys

| Key | Action |
| --- | --- |
| `Ctrl+Space` | Switch Ambient / Command Center (global in Electron, in-window in a browser) |
| `/` or just start typing | Open the text input |
| `Esc` | Close the input; otherwise interrupt the running task |
| `Enter` | Send |

The window animates between modes and remembers the last one (and the pin state).
The pin button keeps the ambient widget on top.

## Protocol

Handled in `src/lib/hub.js` (socket, reconnect, auth/register/subscribe) and
`src/lib/store.js` (state). Unknown message types are ignored.

## Mock hub

Develop and screenshot the UI without the real hub:

```
npm run mock                      # ws://localhost:7865/ws + REST on the same port
npx vite                          # in another terminal, open http://localhost:5173
```

Type anything: the mock plays a scripted task (search fails, recovers, asks to approve
an email, raises a proactive card, then speaks). `MOCK_SPEED=2` runs it faster,
`MOCK_TOKEN=x` requires auth (`?token=x` on the page URL for a browser), and
`POST /__mock/run` starts the scenario without a client message. `npm run shots`
regenerates `docs/screenshots/` (needs Playwright's Chromium; set `CHROME_PATH` to a
Chrome/Chromium binary if it is not installed).

In a plain browser the client reads `?hub=ws://host:7865/ws&token=...` instead of
`config.json`.
