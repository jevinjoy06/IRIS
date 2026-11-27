"""R2-02 universal quick capture: classify a typed or spoken line (note / task / event), store it, route it.

Deterministic first (``parse``); an injectable fast-role JSON fallback only when the rules are unsure. Nothing here
talks to a model, the network or a device on its own: ``route`` takes a ``call`` function so the API layer (Q2)
decides how tool calls go through the normal risk gate.
"""
