"""Persona as configuration (design 7.1).

The tuned PERSONA / PERSONA_AGENT texts stay in ``hub/agent/prompts.py`` (the golden source). This module compiles
the variant for the ``persona_humor`` (0 none .. 3 playful; 1 = today) and ``persona_verbosity`` (terse | normal |
chatty) settings by replacing or appending single lines. At the defaults the output is BYTE-IDENTICAL to the golden text
(with the owner token filled from the ``owner_name`` setting, else the 'name' memory fact, else "the user") (``tests/test_persona.py`` pins it). Canned strings are only for safety/failure fallbacks; this module adds none.
"""
from __future__ import annotations

import logging

log = logging.getLogger("iris.persona")

DEFAULT_HUMOR = 1
DEFAULT_VERBOSITY = "normal"

_REPLY_HUMOR_LINE = ("- Humor is situational and dry — a brief, wry aside about the specific thing that just happened. "
                     "Never a generic joke, pun, or canned quip, and never more than one line of it.")
_AGENT_HUMOR_FRAGMENT = "At most one wry line, never canned."

_REPLY_HUMOR = {
    0: "- No humor: stay straight and factual. No wry asides, no jokes, no banter.",
    2: ("- Humor is welcome and dry — a wry aside about the specific thing that just happened is fine when it fits, "
        "up to a sentence. Never a generic joke, pun, or canned quip."),
    3: ("- Playful when the moment allows it: banter, a light tease, a running joke from this conversation. "
        "Never a canned quip, never at the cost of getting the answer across, and never in a failure report."),
}
_AGENT_HUMOR = {
    0: "No humor at all.",
    2: "A wry line is welcome when it fits, never canned.",
    3: "Playful banter is fine when the moment allows it, never canned and never in a failure report.",
}
_VERBOSITY = {
    "terse": "- Keep it as short as you can: a phrase or one sentence unless boss asks for detail.",
    "chatty": "- Boss likes some conversation: two or three sentences are fine when they add something. Still no filler.",
}


def _settings() -> tuple[int, str]:
    try:
        from hub import settings
        conf = settings.get_all()
        humor, verb = conf.get("persona_humor", DEFAULT_HUMOR), conf.get("persona_verbosity", DEFAULT_VERBOSITY)
    except Exception:  # noqa: BLE001 - a settings failure must not break prompt building
        log.exception("persona settings unreadable; using defaults")
        return DEFAULT_HUMOR, DEFAULT_VERBOSITY
    return (humor if isinstance(humor, int) and 0 <= humor <= 3 else DEFAULT_HUMOR,
            verb if verb in ("terse", "normal", "chatty") else DEFAULT_VERBOSITY)


def _compile(base: str, humor_old: str, humor_new: dict[int, str], humor: int, verbosity: str) -> str:
    out = base
    if humor != DEFAULT_HUMOR and humor in humor_new:
        if humor_old not in out:  # the golden text drifted: leave it alone rather than corrupt it
            log.warning("persona humor line not found; leaving the persona text unchanged")
        else:
            out = out.replace(humor_old, humor_new[humor], 1)
    extra = _VERBOSITY.get(verbosity)
    return out + "\n" + extra if extra else out


def reply_persona(humor: int | None = None, verbosity: str | None = None) -> str:
    """The reply-path persona for the given (or configured) humor and verbosity."""
    from hub.agent import prompts
    h, v = _settings()
    out = _compile(prompts.PERSONA, _REPLY_HUMOR_LINE, _REPLY_HUMOR, h if humor is None else humor,
                   v if verbosity is None else verbosity)
    return prompts.render_owner(out, prompts.owner_name())


def agent_persona(humor: int | None = None, verbosity: str | None = None) -> str:
    """The agent-path persona for the given (or configured) humor and verbosity."""
    from hub.agent import prompts
    h, v = _settings()
    out = _compile(prompts.PERSONA_AGENT, _AGENT_HUMOR_FRAGMENT, _AGENT_HUMOR, h if humor is None else humor,
                   v if verbosity is None else verbosity)
    return prompts.render_owner(out, prompts.owner_name())
