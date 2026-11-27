# Conversation continuity

Facts, procedures, settings and activity are hub-wide. The live conversation is now too: one thread per user (key `user_id`, default `owner`), shared by every device. Code: `hub/conversation.py`, wired in `hub/server.py` (`/ws`).

## Behavior
- **Attach.** A new socket joins the live conversation if any socket is on it; else the user's most recent session if its last turn is newer than `conversation_resume_minutes` (setting, default 120); else a new session (the previous open/warm one is closed).
- **hello.** Optional first frame after `register_device`: `{"type":"hello","resume":"<session_id>|new"}`. Omit `resume` to just receive the current thread. `new` moves every attached device to a fresh conversation. A specific id switches only this socket (reopening closed sessions). The hub answers with `{"type":"conversation","session_id","resumed","label","devices","history":[{role,text,device,at}]}`. Old clients that never send hello still attach automatically and are unaffected (no extra frames).
- **Mirror.** One session, many sockets. Tokens, `done`, steps and approval cards go to all attached sockets; other devices also get `{"type":"user_message","text","device"}` ("said on laptop"). Audio plays only on the device that spoke. An approval answered anywhere resolves once; the hub sends `{"type":"confirm_resolved","request_id"}` so other UIs dismiss the card. `interrupt` from any attached device cancels the running turn.
- **Busy.** Turns serialize per conversation; a second device's message is refused with `{"type":"error","code":"busy","text":"IRIS is busy on laptop..."}` followed by `done`.
- **Context.** Model history is the last 20 user/assistant turns of the session (any device) plus a note "Previous turn from <device> at <time>" when the last turn came from another device. Each user turn stores its `device`.
- **Lifecycle.** The silence monitor works per conversation (check-in 3 min, warm 10 min, close at max(30 min, resume window)); the live thread ends only when the last socket leaves, then it is marked warm (an unused empty session is deleted). Goodbye/idle-close rotates all sockets to a new session.
- **Safety is per connection.** Injected-content taint is cleared when a socket becomes the first on a session; pending confirmations and ask_user prompts are tied to the running turn, not inherited.

## Handoff (R2-01)
"Continue on my laptop": the `handoff_to(device, include)` tool records an offer (`hub/handoff.py`, 10 min, links / files under Documents, Downloads, Desktop up to 25 MB / app names) and `hub/handoff_ws.py` pushes it to the other device's chat socket. Nothing moves until that device accepts.
- Hub to device: `handoff_offer {id, from, expires, artifacts}` (file paths stay on the hub), then after accept `handoff_items {id, items}` (links, apps) and, per file, `handoff_file_start {id,index,name,size,sha256,chunks}`, `handoff_file_chunk {id,index,seq,data}` (base64, 96 KiB raw per frame, under the 256K frame cap), `handoff_file_end`. `handoff_result {id,status}` also goes to the offering device.
- Device to hub: `handoff_accept {id}` / `handoff_decline {id}`, only from the receiving device. A late, repeated or wrong-device answer gets an error frame.
- Files are re-validated and re-hashed at send time (roots, protected paths, size, SHA-256 must still match the offer).
- Accepting moves spoken output to the accepting socket (`Conversation.audio_ws`) until another device starts a turn.

## REST
`GET /api/conversations` now returns `label, status, last_at, devices, live, connected_devices` besides the old fields, newest activity first. Resuming goes through the WS hello.

## Client (clients/laptop)
Conversations view in Command Center (list, Continue, New conversation); ambient mode shows "Picking up where you left off" after a resume.

## Known limits
- If the socket that started a turn disconnects, that turn is cancelled for everyone.
- The mock hub emulates the protocol but cannot run here without `ws` in node_modules.
