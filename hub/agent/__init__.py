"""Agent layer: triage, the plan/act/observe task runner, risk gate, procedures.

Modules here import the tool registry, so this __init__ stays empty to avoid
import cycles (hub.tools.remote_exec imports hub.agent.risk).
"""
