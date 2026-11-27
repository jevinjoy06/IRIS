"""Risk classification of the Canvas tools: pure data, every tool is read-only and nothing here can write."""
from __future__ import annotations

TOOLS = ("canvas_assignments", "canvas_course", "canvas_announcements", "grades_check", "canvas_upcoming",
         "canvas_modules", "canvas_files", "canvas_discussions", "canvas_grade_whatif")
POLICY = {n: "read_only" for n in TOOLS}
# Tools whose results must never be repeated outside the conversation.
SENSITIVE = frozenset({"grades_check", "canvas_grade_whatif"})
# Results are point-in-time and private (grades, classmates' text, course files): fact extraction skips these turns.
# hub/tools/registry.py mirrors this set in TRANSIENT_TOOLS (tests/test_canvas_deeper.py keeps them equal).
TRANSIENT = frozenset({"grades_check", "canvas_grade_whatif", "canvas_upcoming", "canvas_modules", "canvas_files",
                       "canvas_discussions"})
