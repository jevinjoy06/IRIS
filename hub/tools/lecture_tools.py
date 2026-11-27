"""R2-04 tool: ``lecture_summarize`` (P1).

Summarise one lecture from the owner's notes / OCR text / transcript, every line backed by a quoted span. With
``make_cards`` it also saves flashcard DRAFTS for the course (never quizzed until the owner approves them), which
is why the tool is gated (a poisoned or unattended turn cannot create drafts). Egress: local (fast local model).
Result text comes from files/transcripts, so it is flagged untrusted (source 'file').
"""
from __future__ import annotations

import logging

from hub.study import lecture
from hub.tools.web_fetch import mark_untrusted

log = logging.getLogger("iris.lecture")

TOOL_DEFINITIONS = [
    {"type": "function", "function": {
        "name": "lecture_summarize",
        "description": "Summarise a lecture from the user's OWN material: notes (pasted, a vault note or a file), OCR "
                       "text of a whiteboard photo, or a transcript. Every summary line quotes the source; returns "
                       "open questions. With make_cards it saves flashcard drafts for the user to approve.",
        "parameters": {"type": "object", "properties": {
            "course": {"type": "string", "description": "Course code/name; used as the flashcard deck"},
            "notes": {"type": "string", "description": "Pasted lecture notes"},
            "note": {"type": "string", "description": "Vault-relative note path to read as the notes"},
            "path": {"type": "string", "description": "File in the file sandbox to read as the notes"},
            "ocr": {"type": "string", "description": "OCR text from a photo of the board or slides"},
            "transcript": {"type": "string", "description": "Lecture transcript text"},
            "make_cards": {"type": "boolean", "description": "Also save grounded flashcard drafts (default false)"}},
            "required": []}}},
]
LECTURE_TOOL_NAMES = frozenset(d["function"]["name"] for d in TOOL_DEFINITIONS)

BRAIN = None      # tests inject a fake brain; None = the local fast model


async def _run(a: dict) -> dict:
    inputs = {k: a.get(k) for k in ("notes", "ocr", "transcript") if isinstance(a.get(k), str)}
    if not inputs.get("notes") and (a.get("note") or a.get("path")):
        from hub.tools.quiz_tools import _read_source
        src = _read_source({"note": a.get("note"), "path": a.get("path")})
        if isinstance(src, dict):
            return src
        inputs["notes"] = src[0]
    deck = " ".join(str(a.get("course") or "").split())[:60] or "default"
    res = await lecture.summarize(inputs, brain=BRAIN, make_cards=bool(a.get("make_cards")), deck=deck)
    return mark_untrusted(res, source="file") if res.get("ok") else res


async def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    if name != "lecture_summarize":
        return {"ok": False, "error": f"unknown tool: {name}"}
    try:
        return await _run(args if isinstance(args, dict) else {})
    except (LookupError, ValueError) as e:
        return {"ok": False, "error": str(e)[:160]}
