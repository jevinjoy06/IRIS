# Calendar and news feeds connector

Subscribe IRIS to **iCalendar (.ics) feeds** and **RSS/Atom feeds**. It answers "what is due this week?",
"when is my next exam?", "any news from X?", and warns you when an assignment is due within 48 hours.
Read only: IRIS can never change anything in these calendars.

## Get a feed address

**Canvas (assignments and due dates)**
1. Open Canvas, go to **Calendar**.
2. Click **Calendar Feed** (bottom right of the sidebar). Copy the long link. (Some schools hide the button; ask your
   school's Canvas admin or use their ICS link.)
3. Tell IRIS: "subscribe to this calendar feed: <link>" and confirm the card. It must start with `https://` or
   `webcal://`.

**Google Calendar**: Settings > your calendar > *Integrate calendar* > **Secret address in iCal format**.
**Outlook / Microsoft 365**: Settings > Calendar > Shared calendars > **Publish a calendar** > copy the ICS link.
**University timetable, holidays, sports fixtures**: any `.ics` / `webcal://` link works.
**News**: any RSS or Atom link (a site's feed icon, or `/feed`, `/rss.xml`).

## Treat the link like a password

A "secret address" lets anyone who has it read that calendar. IRIS stores it in its encrypted secret store, never
shows it again (lists show only the site name), and keeps it out of logs. If a link leaks, reset it in Canvas/Google
and re-subscribe. Links must be `https`.

## Tools

- `feed_add` (asks first; the card shows the full address), `feed_remove` (asks first), `feed_list`
- `feed_upcoming` (events and due dates; `only: due` for deadlines), `feed_search`, `feed_news`

Up to 20 feeds. Feeds are refreshed at most every 15 minutes with conditional requests (ETag), and if a refresh fails
IRIS shows the last good copy and says so.

## Deadline alerts

About every 15 minutes IRIS looks for assignment-like items (Canvas assignments, to-dos, anything titled
due/deadline/quiz/exam) and raises one card when one is due within 48 hours and one more within 24 hours.

## CalDAV (read only)

CalDAV calendars (Nextcloud, Fastmail, iCloud with an app password) can be added by the hub admin (`hub.connectors.feeds.service.add_caldav`; a Settings form comes with the Connections screen); the username and
password go straight into the secret store and are only sent to that server over https. The model never sees them.
Writing to CalDAV is deliberately not supported.

## Safety

- Fetches use IRIS's SSRF-pinned client: addresses that resolve to your own machine or network (including through a
  redirect) are refused, redirects are limited, files over 1 MB are refused.
- Calendar parsing is a small hand-written reader: no XML entity expansion, no scripts, recurrence rules are capped
  (so a "repeat every second forever" bomb cannot hang IRIS). RSS/Atom files containing DOCTYPE/ENTITY declarations are
  refused outright.
- Event descriptions and headlines are written by third parties. IRIS reports them as data and never follows
  instructions found in them; while such text is in the conversation, anything that changes something asks first.
