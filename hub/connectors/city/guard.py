"""Ingest guard for city feed text (G6, G12): fields are allowlisted by the parsers, free text is scrubbed here.

Conditions only: if free text looks like it names or describes a person or vehicle (plate, phone, email, age and
gender phrase, victim/suspect/driver + a name) the WHOLE text is dropped and only the structured type is kept.
Heuristics are a second layer; the first is that parsers copy only allowlisted fields.
"""
from __future__ import annotations

import re

_CTRL = re.compile("[\x00-\x1f\x7f-\x9f​-‏‪-‮⁦-⁩﻿<>]+")
_PII = (
    re.compile(r"\b[A-Z]{2,3}[- ]?\d{3,4}\b|\b\d{3}[- ]?[A-Z]{3}\b"),                          # TX-style plates
    re.compile(r"(?<!\d)(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4}(?!\d)"),                  # phone numbers
    re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"),                                                    # email
    re.compile(r"\b\d{1,3}[- ]?(?:year|yr)s?[- ]?old\b|\bage[sd]?\s+\d{1,3}\b", re.I),          # ages
    re.compile(r"(?i:\b(?:victim|suspect|driver|passenger|pedestrian|cyclist|rider|owner)s?\b)[^.]{0,40}"
               r"\b[A-Z][a-z]+ [A-Z][a-z]+"),                                                    # role + a name
    re.compile(r"\b(?:DOB|date of birth|license plate|plate number|VIN)\b", re.I),
)
# A `where` argument must be a plain road/place name.
_ROAD_OK = re.compile(r"^[A-Za-z0-9 .'/&-]{1,40}$")


def clean_text(text: object, cap: int = 160) -> str:
    """Strip control/zero-width/bidi characters and angle brackets, collapse whitespace, cap length."""
    s = " ".join(_CTRL.sub(" ", str(text if text is not None else "")).split())
    return s if len(s) <= cap else s[:cap - 1] + "…"


# Texas route designations ("FM 2818", "US 290", "SH 6") look like plates; they are roads, so mask them first.
_ROAD_REF = re.compile(r"\b(?:SH|FM|US|IH|BU|BS|RM|SL|SS|PR|CR|SP|FR|I)[- ]?\d{1,4}[A-Z]?\b")


def has_pii(text: str) -> bool:
    masked = _ROAD_REF.sub(" ", text)
    return any(p.search(masked) for p in _PII)


def scrub_text(text: object, cap: int = 160) -> str:
    """Cleaned text, or "" when it looks like it describes a person or vehicle."""
    s = clean_text(text, 2000)
    if not s or has_pii(s):
        return ""
    return clean_text(s, cap)


def check_road_arg(value: object) -> tuple[str | None, str | None]:
    """(road filter, error). Only plain road/place names; person, plate, phone, email shapes are refused."""
    if value is None or value == "":
        return None, None
    if not isinstance(value, str):
        return None, "where must be a road or place name"
    v = value.strip()
    if not _ROAD_OK.match(v):
        return None, "where must be a short road or place name"
    if has_pii(v) or re.search(r"\d{5,}", v):
        return None, ("IRIS only reports road and weather conditions; it does not look up people, plates, phone "
                      "numbers or vehicles.")
    return v, None


def in_texas(lat: float, lon: float) -> bool:
    return 25.5 <= lat <= 36.7 and -106.8 <= lon <= -93.4
