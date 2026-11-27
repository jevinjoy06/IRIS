"""R2-03 unified mail triage: one read-only view over the owner's Gmail and Outlook inboxes.

``unify`` maps each provider's already-normalised messages to a common ``Thread``; ``triage`` sorts threads into
buckets deterministically and may add a closed-vocabulary label from the fast local model (no tools, untrusted
input). Nothing here writes, sends or moves mail; drafts and batch send belong to a later chunk behind the risk gate.
"""
