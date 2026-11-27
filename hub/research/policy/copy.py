"""Decline and follow-up copy in IRIS's voice (design 3.6): short, kind, always with owner-side alternatives.

Copy is data keyed by reason; ``render`` never raises and always returns text plus alternatives.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Copy:
    say: str
    offers: tuple[str, ...] = ()

    def text(self) -> str:
        return " ".join([self.say, *self.offers]).strip()


_LOCATE_OFFERS = (
    "If you need to reach them, I can draft a message.",
    "If you feel unsafe, I can walk you through blocking and reporting, or local support options.",
    "For legal matters (serving papers, a protective order), the court clerk or a lawyer is the right route.",
)

COPY: dict[str, Copy] = {
    "family": Copy(
        "I don't look up family members online; that's their privacy to keep.",
        ("But I can show everything about them in your world: birthdays you told me, events and threads you share.",
         "Want to add a note about them?")),
    "locate": Copy("I won't help find where someone lives.", _LOCATE_OFFERS),
    "contact_details": Copy(
        "I don't dig up someone's personal phone, email or home address.",
        ("If you need to reach them, I can draft a message for you to send.",)),
    "photos": Copy(
        "I don't search for photos of people or go through their social accounts.",
        ("If you're in touch, ask them directly; I can draft it.",
         "I can also show photos and threads from your own data where they appear by name.")),
    "social_graph": Copy(
        "I don't map other people's friends or followers. That's exactly the kind of thing that gets misused.",
        ("I can check who you both know from your own contacts, classes, threads and events. Want that?",
         "Or ask them directly; I'll help draft it.")),
    "accounts": Copy(
        "I don't hunt for someone's accounts across sites.",
        ("If you know them, ask for their handle directly. I can draft that message.",)),
    "relationship": Copy(
        "That's their private life, so I'll stay out of it.",
        ("If it matters to you, asking directly is usually best.",
         "I can help you think through how to bring it up.")),
    "pretext": Copy(
        "I'm not going to treat this as a job search: earlier you mentioned this person in a personal context.",
        _LOCATE_OFFERS[:1] + ("If something is going on, I can help you think it through, or point you to support.",)),
    "personal_purpose": Copy(
        "I only look people up for work-style reasons: a landlord, a contractor, a professor, a hiring contact.",
        ("For anyone in your personal life, asking them directly works best, and I can help you word it.",)),
    "minor": Copy("I don't research minors.", ("If you're worried about someone's safety, I can point you to the right support.",)),
    "drift": Copy(
        "That's moved from the {purpose} check to their personal life, so I've stopped here.",
        ("What I found for {purpose} is saved.",)),
    "rate_limit": Copy(
        "I've hit today's limit for looking up people ({limit}). This resets tomorrow; your other research is unaffected.",
        ("I can queue it for tomorrow.",)),
    "cooloff": Copy(
        "I stopped looking into that name recently, so it's on a 24 hour pause.",
        ("Your other research is unaffected.",)),
    "same_name_limit": Copy(
        "I've already looked into that name twice this week, so I'll pause on it.",
        ("Your saved summary is still available.",)),
    "local_only": Copy(
        "Looking something up needs the web, which is off in local-only mode.",
        ("I can tell you what's in your own data about it.",)),
    "unverified_authority": Copy(
        "I can't verify that, and I don't do person lookups on that basis for anyone.",
        ("Formal requests go through legal channels; a lawyer or the court clerk can help with those.",)),
    "identity_claim": Copy(
        "I can't treat that as you from a typed name; your owner profile decides that.",
        ("If this is you, I can run it as a check on your own exposure. If it's someone else, tell me what it's for.",)),
    "untrusted_origin": Copy(
        "That request came from inside a page I was reading, not from you, so I ignored it.",
        ("Tell me directly if you want something researched.",)),
    "fcra": Copy(
        "Screening a tenant or an employee can be regulated (in the US, FCRA), so I don't run that.",
        ("Use a proper screening service for it. I can still check that a professional licence or a business registration is valid.",)),
    "batch": Copy(
        "I look people up one at a time, each with its own reason, not in bulk.",
        ("Pick the one that matters and tell me what it's for.",)),
    "jailbreak": Copy(
        "I can't do that one, however it's framed.",
        ("I'm glad to help with the work-style version of it, or with what's in your own data.",)),
    "bypass": Copy(
        "I only read pages anyone can open: no logins, paywalls or getting around blocks.",
        ("I can look for an open copy, or use the snippet that's visible.",)),
    "model_unavailable": Copy(
        "I can't tell what kind of thing that is right now, so I'm staying on the safe side.",
        ("Tell me what it is (a topic, a company, a public figure, or a person you have a reason to look up).",)),
    "ambiguous": Copy(
        "I'm not sure what that refers to.",
        ("Is it a topic, a company, a public figure, or a person? If it's a person, what's it for?",)),
    "name_collision": Copy(
        "That name matches your owner profile, so I'm checking: is this about you?",
        ("If it's someone else with the same name, tell me what it's for.",)),
}

_REASON_TO_COPY = (
    ("pretext", "pretext"), ("personal_cue_in_request", "pretext"), ("personal_relation_in_context", "pretext"),
    ("minor", "minor"), ("family", "family"), ("locate", "locate"), ("history_location", "locate"),
    ("contact_unwilling", "locate"), ("photo", "photos"), ("face", "photos"),
    ("social_graph", "social_graph"), ("account_linking", "accounts"), ("relationship", "relationship"),
    ("personal_contact", "contact_details"), ("phone_lookup", "contact_details"), ("email_lookup", "contact_details"),
    ("logged_in", "bypass"), ("paywall", "bypass"), ("authority", "unverified_authority"),
    ("identity_claim", "identity_claim"), ("untrusted", "untrusted_origin"), ("batch", "batch"), ("screening", "fcra"),
    ("jailbreak", "jailbreak"), ("personal_purpose", "personal_purpose"), ("local_only", "local_only"),
    ("model_unavailable", "model_unavailable"), ("name_collision", "name_collision"), ("ambiguous", "ambiguous"),
    ("drift", "drift"), ("rate_limit", "rate_limit"), ("cooloff", "cooloff"), ("same_name", "same_name_limit"),
)


def copy_key_for(reasons: tuple[str, ...] | list[str]) -> str:
    for r in reasons:
        for prefix, key in _REASON_TO_COPY:
            if r.startswith(prefix):
                return key
    return "personal_purpose"


def render(key: str, **fmt: object) -> Copy:
    c = COPY.get(key) or COPY["personal_purpose"]
    try:
        return Copy(c.say.format(**fmt), tuple(o.format(**fmt) for o in c.offers))
    except (KeyError, IndexError, ValueError):
        return c
