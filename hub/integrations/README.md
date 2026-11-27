# Google integration (Calendar + Gmail, read-only)

Disabled until you supply OAuth credentials. With none present, everything
degrades quietly: the poller is a no-op (one log line), and the tools return
`{"ok": false, "error": "Google not connected. Open Connections and connect Google."}`.

## Setup (one time, human steps)

1. https://console.cloud.google.com/ : create a project.
2. APIs & Services > Library: enable **Google Calendar API** and **Gmail API**.
3. OAuth consent screen: External, status **Testing**; add your Google account as a **test user**.
4. Credentials > Create credentials > OAuth client ID > **Desktop app**.
5. Download the JSON to `hub/google/client_secret.json` (or `$IRIS_GOOGLE_DIR/client_secret.json`).
6. `pip install -r hub/requirements.txt`, then `python scripts/google_auth.py`
   (opens the browser consent flow, writes `hub/google/token.json`).

Testing-mode refresh tokens expire after 7 days; re-run the script if the hub logs "not authorized".

## Privacy model

- Scopes: `calendar.readonly` and `gmail.readonly` only. No send/modify/compose scope exists, so outbound email is impossible through this module (asserted in tests).
- Mail results contain metadata plus a snippet capped at 300 chars with HTML stripped. Full bodies only if code passes `include_body=True` (no tool does).
- Credentials, token and poller state live in `hub/google/` (git-ignored). Nothing leaves the machine except calls to Google.

## Modules

- `google.py` `GoogleClient`: `is_configured()`, `is_authorized()`, lazy refresh; errors `NotConfigured`, `NotAuthorized`, `ApiError`.
- `calendar.py`: `upcoming_events`, `next_event`, `events_starting_within`.
- `gmail.py`: `unread_summary`, `search`, `unread_count`.
- `poller.py` `GooglePoller`: signals for meetings within 15 min (once per event/start/lead), new important or known-contact mail (first poll is a silent baseline), morning briefing (first poll after 07:00 local, once per day). State in `hub/google/poller_state.json`.
- `tools.py`: `TOOL_DEFINITIONS`, `DISPATCH` (`calendar_agenda`, `email_unread`, `email_search`).

## Wiring (orchestrator)

Lifespan (`hub/server.py`), with the event bus publish function:

```python
from hub.integrations.google import get_default_client
from hub.integrations.poller import GooglePoller

google_poller = GooglePoller(
    get_default_client(),
    lambda payload: bus.publish("signal", payload),   # sync or async callable
    interval=180,
)
google_poller.start()        # inside the running loop; safe when Google isn't set up
...
await google_poller.stop()   # on shutdown
```

Registry (`hub/tools/registry.py`):

```python
from hub.integrations.tools import TOOL_DEFINITIONS as _G_DEFS, DISPATCH as GOOGLE_DISPATCH
TOOL_DEFINITIONS += _G_DEFS
# in async dispatch:
if tool_name in GOOGLE_DISPATCH:
    return json.dumps(await GOOGLE_DISPATCH[tool_name](tool_input))
```

Handlers return JSON-serializable dicts; they run Google calls in a thread so the loop never blocks.
Optional: pass `known_contacts=[...]` to the poller to also alert on mail from specific senders.
