"""NF-08 voice scenes (owner-defined routines): named, ordered steps over existing tools.

A scene is DATA, not code: ``steps = [{"tool": ..., "args": {...}}]`` (the AV2 composite-tool ``steps`` schema), so
the same store can later hold promoted procedures. Nothing a scene does bypasses the risk gate: every step goes
through ``registry.async_dispatch`` like a typed request, so risky steps still ask for confirmation, and an
unattended run (nobody to ask) may only use the read-only allowlist.
"""
