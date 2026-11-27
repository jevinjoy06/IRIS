"""watch: notify-on-change monitor for web pages, feeds, files and folders (tools ``watch_add/list/remove``).

Checks are CPU only (hash, difflib, deterministic conditions); no model runs unless the owner asks for a summary.
Page text is third-party data: it is stored, never put into notification titles/bodies/speech, and always returned
to the model as an untrusted tool result. See docs/plans/2026-11-20-tools-watch-plan-checkpoint.md section 1.
"""
