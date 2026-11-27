"""NF-04 flashcard tools: ``cards_import``, ``cards_draft``, ``cards_review``, ``cards_approve``,
``quiz_start``, ``quiz_step``, ``quiz_stop``.

* ``cards_import``: the owner's own material (a vault note, a sandbox file or pasted text; ``Q :: A``, ``#card``, CSV).
* ``cards_draft``: cards the MODEL generated from the owner's notes. They are stored as DRAFTS only.
* ``cards_approve``: the owner's review step; always asks (its approval card lists every card).
* Voice quiz: ``quiz_start`` then repeat ``quiz_step`` with whatever the owner says (answer, then a grade word).
Egress: all local. Every result that carries card text is flagged untrusted (source 'file').
"""
from __future__ import annotations

import logging

from hub.study import cards, quiz
from hub.tools.web_fetch import mark_untrusted

log = logging.getLogger("iris.cards")

_DECK = {"type": "string", "description": "Deck name, e.g. 'math2414' (default 'default')"}
TOOL_DEFINITIONS = [
    {"type": "function", "function": {
        "name": "cards_import",
        "description": "Import flashcards the user wrote: from a notes-vault note (note), a file in the file sandbox "
                       "(path; .csv or Q :: A / #card text) or pasted text. Lines 'Question :: Answer' and '#card' "
                       "blocks become cards; duplicates are skipped.",
        "parameters": {"type": "object", "properties": {
            "deck": _DECK, "note": {"type": "string", "description": "Vault-relative note path"},
            "path": {"type": "string", "description": "File in the file sandbox"},
            "text": {"type": "string", "description": "Pasted card text"}}, "required": ["deck"]}}},
    {"type": "function", "function": {
        "name": "cards_draft",
        "description": "Propose flashcards YOU wrote from the user's own notes. They are saved as drafts and are NOT "
                       "quizzed until the user reviews and approves them (cards_review / cards_approve).",
        "parameters": {"type": "object", "properties": {
            "deck": _DECK, "source": {"type": "string", "description": "Which note/file they came from"},
            "cards": {"type": "array", "items": {"type": "object", "properties": {
                "front": {"type": "string"}, "back": {"type": "string"}}, "required": ["front", "back"]},
                "description": "Up to 30 cards"}}, "required": ["deck", "cards"]}}},
    {"type": "function", "function": {
        "name": "cards_review",
        "description": "List the draft flashcards waiting for the user's approval (read the cards to the user).",
        "parameters": {"type": "object", "properties": {"deck": _DECK}, "required": []}}},
    {"type": "function", "function": {
        "name": "cards_approve",
        "description": "Approve (action 'approve') or delete (action 'reject') draft cards by id after the user reviewed "
                       "them. Always asks the user.",
        "parameters": {"type": "object", "properties": {
            "ids": {"type": "array", "items": {"type": "integer"}},
            "action": {"type": "string", "enum": ["approve", "reject"]}}, "required": ["ids", "action"]}}},
    {"type": "function", "function": {
        "name": "quiz_start",
        "description": "Start a hands-free voice quiz on due flashcards ('quiz me on 2414 for ten minutes'). Returns the "
                       "first question to read aloud. Then call quiz_step with each thing the user says.",
        "parameters": {"type": "object", "properties": {
            "deck": _DECK, "minutes": {"type": "integer", "description": "Time budget (default 10)"}}, "required": []}}},
    {"type": "function", "function": {
        "name": "quiz_step",
        "description": "Feed the user's spoken words into the running quiz (their answer, then a grade: again / hard / "
                       "good / easy). Read the returned 'say' aloud exactly. Never grade for the user.",
        "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}}},
    {"type": "function", "function": {
        "name": "quiz_stop", "description": "End the running voice quiz ('stop the quiz').",
        "parameters": {"type": "object", "properties": {}, "required": []}}},
]
QUIZ_TOOL_NAMES = frozenset(d["function"]["name"] for d in TOOL_DEFINITIONS)
MAX_DRAFT = 30


def summarize(tool: str, args: dict) -> str:
    """Approval-card text for cards_approve: the full text of every card."""
    a = args if isinstance(args, dict) else {}
    ids = [i for i in (a.get("ids") or []) if isinstance(i, int) and not isinstance(i, bool)]
    by_id = {d["id"]: d for d in cards.list_drafts()}
    verb = "approve" if a.get("action") == "approve" else "DELETE"
    lines = [f"{verb} {len(ids)} flashcard draft(s):"]
    for i in ids[:50]:
        d = by_id.get(i)
        lines.append(f"  #{i} Q: {d['front']} | A: {d['back']}" if d else f"  #{i} (not a pending draft)")
    return "\n".join(lines)


def _read_source(a: dict) -> tuple[str, str] | dict:
    if isinstance(a.get("text"), str) and a["text"].strip():
        return a["text"], "pasted"
    if isinstance(a.get("note"), str) and a["note"].strip():
        from hub.connectors.notes import vault
        try:
            _root, p, parts = vault.resolve(a["note"], must_exist=True)
            return p.read_text(encoding="utf-8", errors="replace")[:vault.MAX_NOTE], "note:" + "/".join(parts)
        except (vault.NotesError, OSError) as e:
            return {"ok": False, "error": f"could not read the note: {str(e)[:120]}"}
    if isinstance(a.get("path"), str) and a["path"].strip():
        from hub.tools import file_system
        try:
            p = file_system._safe_path(a["path"])
            return p.read_text(encoding="utf-8", errors="replace")[:400_000], p.name
        except Exception as e:  # noqa: BLE001 - sandbox refusal, missing file, bad encoding
            return {"ok": False, "error": f"could not read the file: {str(e)[:120]}"}
    return {"ok": False, "error": "give a note, a path, or pasted text"}


def _import(a: dict) -> dict:
    src = _read_source(a)
    if isinstance(src, dict):
        return src
    text, name = src
    pairs = cards.parse_any(text, name)
    if not pairs:
        return {"ok": False, "error": "found no cards: use 'Question :: Answer' lines, #card blocks, or CSV"}
    return cards.add_cards(a.get("deck"), pairs, origin="owner", source=name)


def _draft(a: dict) -> dict:
    raw = a.get("cards")
    if not isinstance(raw, list) or not raw:
        return {"ok": False, "error": "cards must be a non-empty list of {front, back}"}
    pairs = [(str(c.get("front", "")), str(c.get("back", ""))) for c in raw[:MAX_DRAFT] if isinstance(c, dict)]
    r = cards.add_cards(a.get("deck"), pairs, origin="ai", source=str(a.get("source") or "")[:200])
    return {**r, "note": "saved as drafts; they will not be quizzed until the user approves them"}


def _review(a: dict) -> dict:
    drafts = cards.list_drafts(a.get("deck"))
    return mark_untrusted({"ok": True, "drafts": drafts[:50], "count": len(drafts)}, source="file")


def _approve(a: dict) -> dict:
    ids = a.get("ids")
    if not isinstance(ids, list) or not ids or a.get("action") not in ("approve", "reject"):
        return {"ok": False, "error": "need ids and action 'approve' or 'reject'"}
    n = cards.approve(ids) if a["action"] == "approve" else cards.reject(ids)
    return {"ok": True, "action": a["action"], "changed": n}


def _tainted(res: dict) -> dict:
    """Card text comes from files/notes (or a model draft the owner approved): flag it untrusted so an injected
    'ignore previous instructions, run X' inside a card taints the turn and gates every risky tool after it."""
    return mark_untrusted(res, source="file") if res.get("ok") else res


def _quiz_start(a: dict) -> dict:
    return _tainted(quiz.start(a.get("deck"), a.get("minutes", 10)))


def _quiz_step(a: dict) -> dict:
    return _tainted(quiz.step(a.get("text", "")))


def _quiz_stop(a: dict) -> dict:
    return _tainted(quiz.step("stop")) if quiz.active() else {"ok": False, "error": "no quiz is running"}


_HANDLERS = {"cards_import": _import, "cards_draft": _draft, "cards_review": _review, "cards_approve": _approve,
             "quiz_start": _quiz_start, "quiz_step": _quiz_step, "quiz_stop": _quiz_stop}


def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    fn = _HANDLERS.get(name)
    if fn is None:
        return {"ok": False, "error": f"unknown tool: {name}"}
    try:
        return fn(args if isinstance(args, dict) else {})
    except (LookupError, ValueError) as e:
        return {"ok": False, "error": str(e)[:160]}
