# Proactivity (quick wins Q1-Q7)

IRIS speaks up through **plays**: small deterministic behaviours (trigger, read data, template, surface).
The model never decides whether to speak.

## What ships

| Play | Id | What you see |
|---|---|---|
| Morning briefing (A1) | `morning` | One card at your first activity of the day (06:00-11:00, after quiet hours): events, unread mail, schedules, overnight tasks, health problems, devices that dropped. Max 5 lines. "Read it to me" speaks the stored text (no model call). Replaces the poller's 07:00 `briefing:*` card. |
| Pre-class / meeting (C1) | `premeeting` | 20 minutes ahead (`premeeting_lead_min`): time, location, Join link (allow-listed hosts only), up to 3 matching local files, leave-by from `places`. |
| Task finished (D1) | `taskdone` | Toast when a task that ran 30 s or more ends; failure count included. |
| Watch this (D2) | `watch` | `watch_process` tool registers a watch (max 3, 12 h); toast when the program exits; "lost track" if the device is gone 5 min. |
| End of day (A2/D6) | `eod` | After 18:00 once you have been idle 10 min (or "wrap up"): tasks, commits, stale uncommitted work in `repos_watch`, first event tomorrow. |
| Battery low (E1) | `battery_low` | Per-device, from context frames (`battery_percent`, `plugged`); hysteresis 15/20 %; critical at 5 %. |
| Device offline (E3) | `device_offline` | A device that was active (idle < 5 min) vanished and stayed gone 10 min. Sleeping devices are silent. |
| Flashcards due (B7) | `cards_due` | At most one nudge a day when enough reviewed cards are due, you are active and no study block is running. |
| Mail digest | `mail_digest` | Off by default. One morning card with counts of urgent and needs-reply mail and up to two sender names. |
| Lecture capture offer | `lecture_capture` | Off by default. After a class for one of your courses ends, offers to summarise your notes (at most two offers a day). |

## Delivery rules

* `hub/autonomy/attention.py` (the attention router) decides how loud each nudge may be. Besides the rules below it uses
  presence (when you are away, asleep, in a meeting or in fullscreen, most items are held or quietened) and taint (a nudge
  marked as third-party text is never spoken or shown as a toast).
* Cards from plays are **sticky**: they stay until you act. Plain info cards from the policy engine auto-dismiss only
  after 8 s of *focused, visible* time. `warn`/`suggest`/toast cards while the window is unfocused raise an OS
  notification (`iris:notify`, click focuses the card). `high/medium/low` urgency labels map to warn/info/info.
* Speech and the hub's own desktop toast are **opt-in** settings: `proactive_speak` (default off), `proactive_toast`.
* **Annoyance budget** (settings, defaults): 4 interrupts/day (toast or speech, 2 per hour burst cap), 3 spoken, 12 cards.
  Over budget is demoted (interrupt to card to digest item shown in the next briefing), never dropped. Critical is exempt.
* **Quiet hours** `23:00-07:30` (minute precision): non-critical items become digest items.
* **Shadow mode**: a play's first `plays_shadow_days` (3) days after it first fires only log what it WOULD have said
  (`play_fires.shadow = 1`). `PlayRunner.set_mode(id, "on")` graduates it early. `watch` is exempt (you asked for it).
* **Feedback** (`nudge_feedback` over the WebSocket: dismiss, snooze+`until`, useful, acted, less, never) is stored in
  SQLite. Snooze is hub-side and re-delivers the card on whichever device is connected. The acceptance posterior per play
  lowers its loudness ceiling (interrupt, card, digest); "Never" mutes it 60 days.
* Every card carries `play`, `key`, `why` ("Why am I seeing this?") and Less of this / Never buttons.

## Safety

Plays are read-only and call no tool except read-only `process_list` (D2) and read-only `git_local` for repos you list.
Unattended `notify` is allowed without an approval card (`risk.UNATTENDED_SAFE`) but still gated when third-party text is in
context; every other tool stays fail-closed. `watch_process` is classified like `timer_set`. Calendar text is sanitized,
never fetched.

## Wiring and seams

* `hub/proactive/clock.py` injectable `Clock` / `FakeClock`; everything in plays takes it.
* `hub/proactive/plays/`: `base` (contract), `runner`, `state` (read facade), `store` (tables), `learning`, `deliver`
  (adapter to the attention router), `compose` (templates; optional `plays_polish` that never changes numbers), one module per play.
* Calendar sources are pluggable: `plays.state.register_calendar_source(name, fn(start, end) -> events)`. Google registers
  itself when authorized; connectors (Canvas/ICS, Outlook) register the same way and C1/A1/A2 pick them up. Event shape:
  `{id, title, start, end, location, meet_link, all_day, declined?}`.
* Tables: `play_fires`, `play_state`, `play_config`, `play_stats`, `nudge_feedback`, `process_watches`.
* Settings added: `plays_enabled`, `plays_disabled`, `plays_shadow_days`, `plays_polish`, `proactive_interrupts_per_day`,
  `proactive_speech_per_day`, `proactive_cards_per_day`, `proactive_speak`, `proactive_toast`, `proactive_gpu_s_per_day`,
  `places`, `repos_watch`, `courses`, `briefing_window`, `eod_window`, `premeeting_lead_min`; `quiet_hours` now defaults
  to `23:00-07:30`.
* Not built yet (later chunks): prepared store, proactivity panel (P04), REST `/api/plays`.

UI capture script: `clients/laptop/mock-hub/proactive-shots.js` (mock hub endpoint `POST /__mock/card`).
