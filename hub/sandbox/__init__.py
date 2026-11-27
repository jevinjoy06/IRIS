"""Sandbox for model-written Python (SE-01): Job Object limits + an audit-hook policy.

Honest status: the audit hook is defence in depth, not a security boundary (follow-up: AppContainer / low-integrity launch) (ctypes tricks
and C extensions can step around it). The boundary on Windows Home is the Job Object
(memory, process count, CPU time, UI restrictions) plus the scrubbed environment from
``hub.tools.safe_env``. An OS firewall rule for the interpreter needs admin rights and is
a separate, optional step that is NOT done here.
"""
