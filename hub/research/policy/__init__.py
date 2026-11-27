"""Subject policy gate for deep research (design section 3).

Public surface: ``SubjectGate``, ``Decision``/``Tier``/``Action``, ``OwnerProfile``, ``ResearchSession``,
``requires_subject_gate``. See docs/research/POLICY.md.
"""
from hub.research.policy.tiers import Action, Capability, Decision, HARD_EXCLUSIONS, Tier
from hub.research.policy.gate import HeuristicLookup, OwnerProfile, SubjectGate

__all__ = ["Action", "Capability", "Decision", "HARD_EXCLUSIONS", "Tier", "HeuristicLookup", "OwnerProfile",
           "SubjectGate"]
