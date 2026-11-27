# The tool router (why IRIS no longer shows the model all its tools)

## The problem in plain words

IRIS has hundreds of tools. The local model that runs tasks can only read about 16,000 tokens at once, and the full
list of tool descriptions alone was about 41,000 tokens. The model never saw most of the list (the newest tools were
the ones cut off), so it said "I should use a tool" and then gave up, or asked "What would you like me to do?".

## What happens now

For every request IRIS picks a short list of tools and offers only those (about 25, roughly 17,000 characters, a
third of what the model can read):

1. **A small core, always offered**: `find_tools`, `web_search`, `file_read`, `file_list`, `file_write`,
   `memory_recall`, `memory_write`, `system_info`, `execute_command`, `timer_set`. Reminders (`schedule`), calendar,
   notes and the other tools are reached through the phrase table below.
2. **The best matches for your request.** The words you used are matched against every tool's name and description
   (`hub/tools/router.py`) and against a hand-written phrase table (`hub/tools/router_aliases.py`), for example
   "resistor", "LED" or "voltage divider" lead to `ee_calc`; "air quality" or "smog" to `weather_air_quality`;
   "papers" and "APA" to `paper_search` and `citation_format`. Tools you used earlier in the conversation, and tools
   you name outright, are ranked up.
3. **Shorter descriptions** for the non-core tools that are picked, so more of them fit.
4. **If the model still needs something else**, it calls `find_tools`; whatever that returns is offered for the rest
   of that task (at most 15 extra).

No AI model is involved in choosing, so it is instant (about 1 ms) and always gives the same answer for the same
request.

## What it does not do (safety)

- **Seeing a tool is not permission to use it.** The router only narrows the list. Every actual call still goes
  through the same checks as before: risk class, approval cards, taint rules, autonomy limits.
- **A tool the model was not offered cannot be run.** If the model names one anyway (for example because text on a web
  page told it to), the call is refused with "use find_tools first" and counts as a failed step. `find_tools` only
  lists tools that are available right now, so Labs-off and local-only restrictions still apply before routing.
- **Third-party tools** (`mcp__*`, `skill__*`) are ranked mostly by their name. Their descriptions are cleaned,
  shortened and capped, so stuffing keywords into a description cannot push a tool up the list.

## When something is missed

If a normal request does not reach the right tool, add a row to `hub/tools/router_aliases.py` (a phrase pattern and
the tools it should reach) and a line to `tests/fixtures/router_goals.json`, then run `pytest tests/test_router.py`.
The corpus needs at least 95% recall, and a generated test proves every tool is reachable by its own purpose phrase.

## Switches

- `IRIS_TOOL_ROUTER=0` goes back to offering everything (not recommended; the model will not see most tools).
- `IRIS_ROUTER_BUDGET_CHARS=<n>` overrides the size of the offered list (default 30% of the agent model's context).
- The activity feed shows "Offering 24 of (all active) tools" at the start of each task (counts only, never your words).
- As a second guard, `hub/models.py` trims tool descriptions if any caller still offers more than half of the context
  window in tool definitions, and logs a warning.
