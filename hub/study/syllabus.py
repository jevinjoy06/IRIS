"""NF-01 syllabus extraction: text in, validated facts out, each with the quoted source line.

Two extractors share one validator. The default is deterministic (line patterns), so nothing here needs a
model. ``extract(text, llm=...)`` accepts a callable ``llm(text) -> str | list`` returning JSON facts
(the Ollama JSON-schema path); its output is validated the same way. A fact is kept only if its ``span``
really occurs in the source text (whitespace-normalised), so the model cannot invent a policy.
No network: a URL is stored as a link by the caller, never fetched here.
"""
from __future__ import annotations

import json
import re
from datetime import date
from typing import Callable

from hub.study.courses import FIELDS

MAX_TEXT = 200_000
MAX_VALUE = 300
_MONTHS = ("january february march april may june july august september october november december").split()
_MON_RE = "|".join(m[:3] + r"[a-z]*\.?" for m in _MONTHS)
DATE_RE = re.compile(rf"\b({_MON_RE})\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s*(\d{{4}}))?", re.I)
NUM_DATE_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b")


def _norm(s: str) -> str:
    return " ".join(str(s).split())


def validate(facts: object, source_text: str) -> list[dict]:
    """Keep well-formed facts whose span is quoted from ``source_text``; drop everything else."""
    if not isinstance(facts, list):
        return []
    hay = _norm(source_text).lower()
    out: list[dict] = []
    for f in facts:
        if not isinstance(f, dict):
            continue
        field, value, span = f.get("field"), f.get("value"), f.get("span")
        if field not in FIELDS or not isinstance(value, str) or not isinstance(span, str):
            continue
        value, span = _norm(value)[:MAX_VALUE], _norm(span)[:500]
        if not value or not span or span.lower() not in hay:
            continue
        out.append({"field": field, "value": value, "span": span})
    return out


def _after_colon(line: str) -> str:
    return line.split(":", 1)[1].strip() if ":" in line else line


def _heuristic(text: str) -> list[dict]:
    facts: list[dict] = []

    def add(field: str, line: str, value: str) -> None:
        facts.append({"field": field, "value": value, "span": line})

    for raw in text.splitlines():
        line = _norm(raw)
        if not line:
            continue
        low = line.lower()
        has_date = bool(DATE_RE.search(line) or NUM_DATE_RE.search(line))
        if re.search(r"\b(midterm|final|exam|test)\b", low) and has_date:
            add("exam_dates", line, line)
        elif "office hour" in low:
            add("office_hours", line, _after_colon(line))
        elif re.search(r"\b(text ?book|required text|required reading)\b", low):
            add("textbook", line, _after_colon(line))
        elif re.search(r"\bdrop(ped|s)?\b", low) and re.search(r"\b(lowest|worst|quiz|score|grade)", low):
            add("drop_policy", line, line)
        elif re.search(r"\blate\b", low) and re.search(r"(%|\bpenalt|\bloses?\b|\baccepted\b|\bpoints?\b)", low):
            add("late_policy", line, line)
        elif "%" in line and re.search(r"\b(homework|quiz|quizzes|exam|midterm|final|project|lab|participation|"
                                       r"grading|grade)", low):
            add("grading_weights", line, _after_colon(line) if low.startswith("grading") else line)
        elif "@" in line or re.search(r"\b(instructor|professor)\b", low):
            add("instructor_contact", line, _after_colon(line))
    return facts


def extract(text: str, llm: Callable[[str], object] | None = None) -> list[dict]:
    """Facts for the owner to review. A failing or empty ``llm`` falls back to the deterministic extractor."""
    text = str(text or "")[:MAX_TEXT]
    if llm is not None:
        try:
            raw = llm(text)
            data = json.loads(raw) if isinstance(raw, str) else raw
            if isinstance(data, dict):
                data = data.get("facts")
            facts = validate(data, text)
            if facts:
                return facts
        except (ValueError, TypeError, RuntimeError, OSError):
            pass
    return validate(_heuristic(text), text)


def parse_date(value: str, today: date | None = None) -> date | None:
    """First calendar date in ``value`` (year defaults to the next occurrence relative to ``today``)."""
    today = today or date.today()
    m = DATE_RE.search(value)
    try:
        if m:
            prefix = m.group(1)[:3].lower()
            mon = next(i for i, x in enumerate(_MONTHS, 1) if x.startswith(prefix))
            day, yr = int(m.group(2)), m.group(3)
        else:
            n = NUM_DATE_RE.search(value)
            if not n:
                return None
            mon, day, yr = int(n.group(1)), int(n.group(2)), n.group(3)
            if yr and len(yr) == 2:
                yr = "20" + yr
        if yr:
            return date(int(yr), mon, day)
        d = date(today.year, mon, day)
        return d if d >= today else date(today.year + 1, mon, day)
    except (ValueError, StopIteration):
        return None


def read_source(path: str) -> str:
    """Text of a syllabus file inside the file sandbox (txt/md or docx/pdf/pptx via doc_text)."""
    from hub.tools import doc_text, file_system
    p = file_system._safe_path(path)
    if p.suffix.lower() in (".txt", ".md"):
        return p.read_text(encoding="utf-8", errors="replace")[:MAX_TEXT]
    return doc_text.extract_text(str(p))[:MAX_TEXT]
