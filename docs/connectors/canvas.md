# Canvas connector (school, read-only)

Lets IRIS answer "what is due this week?", "what am I missing?", "any announcements?", "what is in the syllabus?" and
"what are my grades?" from your school's **Canvas** account. It is **read-only**: there is no code path that submits
work, posts, replies, messages, enrolls or changes anything, and it never signs in as anyone but you. It complements
the calendar-feed connector ([feeds.md](feeds.md)), which only sees due dates published in the ICS feed; this one reads
the Canvas API (submission state, missing work, announcements, syllabus, modules, grades).

## Tools

| Tool | What it does |
|---|---|
| `canvas_assignments` | Upcoming (next N days) and/or missing assignments across active courses: due date, points, submission state (never your score). |
| `canvas_course` | Active course list, or one course's details (term, plain-text syllabus summary) or modules. |
| `canvas_announcements` | Recent announcements, newest first, as plain text. |
| `canvas_upcoming` | What is due across all courses (Canvas planner: assignments, quizzes, discussions, events), soonest first. "What's due this week?" |
| `canvas_modules` | One course's modules and items; `view=due` shows only items due in the next N days. |
| `canvas_files` | `list` a course's files; `fetch` ONE listed file into the scratch folder (e.g. the syllabus PDF). |
| `canvas_discussions` | Discussion topics, or one topic's replies (classmates' text, treated as untrusted). |
| `grades_check` | Current overall grade (letter and percent) per course. Summary only. |
| `canvas_grade_whatif` | "What if I get an 85 on the final?" / "What do I need on the final for an 85?" Pure arithmetic over your assignment groups and weights. |

`grades_check` and `canvas_grade_whatif` share one connector entry (**Canvas grades (sensitive)**) because grades are the most sensitive thing
Canvas holds: it is **OFF by default**, even when a Canvas token exists: turn it on explicitly in Settings > Connectors (it is
listed in `Registry.OPT_IN_ONLY` and recorded in the admin-only `connectors_opt_in` setting). `grades_check` needs BOTH
**Canvas (school)** and **Canvas grades (sensitive)** to be on; switching either off stops it and the token is not read.
It reuses the Canvas address and
token you configure on **Canvas (school)**. `canvas_grade_whatif` never writes to Canvas, its results are sensitive and transient (the turn is skipped by
memory fact extraction). Results are marked private, there is no per-assignment grade export and no
bulk dump, the cap is 30 courses and 6 calls a minute, and the tool tells the model not to repeat grades elsewhere.

## Connect Canvas (what YOU do)

1. Sign in to Canvas in a browser. Go to **Account > Settings**.
2. Under **Approved Integrations**, click **+ New Access Token**. Purpose: `IRIS (read only)`. Set an **expiry date**
   (a few months is sensible). Click **Generate Token** and copy the long value now: Canvas shows it once.
   (If your school disables manual tokens, ask Canvas support/IT for a read-only API token or an approved developer
   key; IRIS needs only the ability to read your own courses.)
3. In IRIS open **Settings > Connectors > Canvas (school)**.
   - **Canvas address**: your school's Canvas web address, e.g. `https://school.instructure.com` (https only, no path,
     no login or port in it, a real host name, not an IP address).
   - **Canvas access token**: paste the token. It goes only to the encrypted credential store (Windows Credential
     Manager / DPAPI), is never shown again, and never appears in config files, logs, approval cards or error text.
4. Turn the connector on. To use grades, also turn on **Canvas grades (sensitive)**.
5. Ask: "what's due this week in Canvas?"

To disconnect: delete the token in Canvas (Account > Settings > Approved Integrations > Delete) and clear it in IRIS.
Revoking in Canvas is the real kill switch; IRIS then reports "needs to be reconnected".

## Owner setup checklist (nothing new to configure if Canvas already works)

1. Canvas token and address are already set (steps above); the new tools reuse them, read-only.
2. Settings > Connectors > **Canvas grades (sensitive)**: turn on if you want `canvas_grade_whatif` (and `grades_check`).
3. Ask: "what's due this week?", "what if I get an 85 on the final in Linear Algebra?", "get me the syllabus for CS 101".
4. Downloaded files land in the IRIS scratch folder (`%TEMP%\iris-scratch\canvas\<course id>\`); delete them any time.
5. If Canvas says "needs to be reconnected", the token expired: create a new one (step 2 above) and paste it again.

## Safety design (W6-15 additions)

- **`canvas_files` fetch** is a disk write, so it asks for approval (never free under taint or unattended); a listing stays free. A scratch quota applies: 40 files / 200 MB per day, and the `canvas/` tree is capped at 150 files / 500 MB (oldest purged first). It only accepts a `file_id` that a `canvas_files` listing produced in the same task/session (ids
  expire after 20 min and are bound to the (actor, task or session) that listed them; a context-less caller gets none; at most 500 per task, 50 tasks). The model never supplies a path: the file is saved as
  `<id>_<sanitized name>.<ext>` under scratch; names are reduced to plain ASCII, no separators, ADS colons, reserved
  device names or bidi characters. Only documents and images (pdf, docx, pptx, xlsx, doc, ppt, xls, txt, md, csv, rtf,
  png, jpg, gif) up to 25 MB; the content type must match the extension and the first bytes must match the format.
  Canvas answers a download with one redirect to its file host: it is followed only to `*.instructure.com` /
  `*.inscloudgate.net` over https, WITHOUT the token; any other host is refused and the request never made.
- **`canvas_grade_whatif`** drops ungraded, excused, unpublished and "omit from final grade" work, applies group weights
  and drop-lowest/highest/never-drop rules, and reports a needed score by bisection. It is arithmetic, not a promise.
- **Proactive hook**: `hub.connectors.canvas.upcoming_for_proactive(hours, limit)` returns not-yet-done items due soon
  through the registry (kill switch, limits, audit apply). It is NOT wired anywhere yet and makes no timer of its own.

## Safety design

- **One host.** Only the address you configured is contacted. It must be https on the default port, with no userinfo,
  no IP literal, no `localhost`/`.local`/`.internal`; DNS must resolve to public addresses only (the same SSRF guard
  as `http_request`) and the connection is pinned to the validated address. Redirects are never followed.
- **Pagination is bounded.** Link headers are followed only when they stay on the same origin under `/api/v1/`; a link to
  another host, a different scheme/port or a loop is refused. Caps: 5 pages, 200 items, 2 MB per response, 45 s per
  call. Low `X-Rate-Limit-Remaining` stops paging; 429 and a rate-limit 403 become a "try again in N s" message.
- **Teacher text is untrusted.** Announcements, syllabus and module titles are stripped to plain text (scripts, styles,
  iframes, SVG, comments and all tags removed; no link target is kept or followed; control and bidi characters removed;
  length capped). Every result is marked `untrusted_source=private` (strict taint), so an injection in an announcement
  cannot trigger any write or outbound tool without your approval.
- **Local-only mode** blocks both connector entries (they are cloud connectors).
- **Token handling.** The token is a `secret` setting in the SecretStore, sent only as an `Authorization: Bearer` header
  to the configured host. Errors are fixed strings (no URL, no body, no token); the audit log records tool names and
  filters only. `tests/test_connector_canvas.py` scans every result, error, log and audit string for the token.

## Not built (on purpose)

Submitting or uploading work, posting discussion replies, sending Canvas messages, acting as another user or
"masquerading", OAuth app registration handled by IRIS, storing a username/password, and any bulk export of grades.

## Developer notes

Code: `hub/connectors/canvas/` (`manifest.py`, `policy.py`, `client.py`, `text.py`, `tools.py`, `school.py` for the W6-15
tools, `whatif.py` for the pure grade arithmetic). Tests: `tests/test_connector_canvas.py`, `tests/test_canvas_deeper.py`. Tests use a fake Canvas
API over `httpx.MockTransport` and never touch the network, a real account or the real credential store.
