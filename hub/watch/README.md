# hub/watch: notify-on-change

Tools `watch_add` / `watch_list` / `watch_remove` register and manage watches on a web page, feed, file or folder. The
runner (`runner.py`, a runtime COMPONENT, 30 s tick) checks due watches with hashing, a stdlib selector walker and
`difflib`. No model call is made per check.

| Piece | File |
|---|---|
| Store, validation, caps (25 active / 50 total, 5 tool-created per day), retention | `store.py` |
| CSS-subset selector, anchor | `select.py` |
| Normalise (NFKC, noise lines), diff, conditions | `normalize.py` |
| Per-kind checks (conditional GET through the pinned http client, rss parser, stat, listing) | `checks.py` |
| Budgets (600 checks and 100 MB per day, 2 concurrent, 1 per 5 min and 12 per hour per host), backoff, expiry | `runner.py` |
| Nudge (label and counts only) and `signals` / `activity` events | `notify.py` |
| On-demand fenced summary (no tools, post-filtered, 20/day) | `summarize.py` |
| REST `/api/watches*` (auth on all, writer scope on mutations) | `api.py` |

## Safety rules

- Web and feed targets are https only, port 443, run through the SSRF guard on every check (a stored target is
  re-validated each run). Redirects to private or non-https addresses are refused. Each check writes an egress ledger row.
- A watch created by the model while the task is tainted is stored `proposed` and never checked until the owner types
  its label in the Watches tab (REST `PATCH` with `confirm_label`). The tool itself can never enable a proposed watch.
- `watch_add` asks unless the target host is already in the request (or it is a file/folder watch); never unattended-safe.
  `watch_remove` pause is free under low taint, resume/delete ask. `watch_list(with_changes=true)` is marked untrusted.
- Notifications carry the owner-visible label and deterministic counts only. Page text is fetched over REST and rendered
  fenced. The bus event has counts and a fixed `low` taint, never content.
- Switches: kill switch (no checks), `IRIS_WATCH=0` or setting `watch_enabled`, local-only / connectors-off (web and feed
  paused, file and folder still run).
- Not built in this lane: auto-summary on change (the `auto_summary` flag and the `auto` cap exist in `summarize.py`; the
  runner does not call it yet), and the "Ask IRIS about this change" card action.
