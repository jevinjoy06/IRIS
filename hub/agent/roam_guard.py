"""Privacy: never roam the owner's files to guess what an unclear request means (live QA 2026-11-22).

"Make it better" (no referent) made the agent list the owner's Downloads and photo folders. A request that does not
mention files, folders, photos, documents or any file-looking name, and that has no search intent of its own, has no
business reading or listing the owner's folders. This is a pure function of (tool, args, the request and the last
three things the owner typed), checked before the call runs, so it works with no model:

* ``check(tool, args, goal, history)`` -> None when the call may go on, else an error string for the model that tells it
  to ask ONE short specific question instead.
* ``is_referentless_edit(text)`` -> True for "make it better" style requests (an action on "it" with nothing named).
* ``is_own_camera_request(text)`` -> True for "pull up my cameras" (IRIS has no access to the owner's own cameras).

Nothing here widens access: it only refuses calls, and only for attended requests typed by the owner (scheduled and
proactive tasks carry their own goal and their own gates).
"""
from __future__ import annotations

import re

# Tools that list or search the owner's folders (a hit does not need a path from the owner), plus file_read, which is
# allowed when the path was named by the owner.
DISCOVERY_TOOLS = frozenset({"file_list", "file_search", "photo_find", "media_find", "find_duplicates", "files_tidy",
                             "disk_usage"})
READ_TOOLS = frozenset({"file_read"})
GUARDED = DISCOVERY_TOOLS | READ_TOOLS

_FILE_REF = re.compile(
    r"\b(?:files?|folders?|director(?:y|ies)|paths?|documents?|docs?|photos?|pictures?|pics?|images?|screenshots?|"
    r"downloads?|desktop|videos?|music|songs?|recordings?|spreadsheets?|pdfs?|word|excel|powerpoint|slides?|csv|zip|"
    r"archives?|drive|usb|notes?|resume|invoices?|receipts?|essays?|reports?|homework|assignments?|syllabus|repo|"
    r"project|source|code|logs?|temp|tmp|sandbox|testbench|rtl|verilog|bitstream|gerbers?|bom|library|libraries|"
    r"disk|storage|space)\b|[\w)]\.[a-z][a-z0-9]{1,4}\b|[a-z]:[\\/]|~[\\/]|(?:^|\s)/[\w.-]+/", re.I)
# an explicit request to look for something: a search verb with an object after it
_SEARCH_INTENT = re.compile(
    r"\b(?:find|search(?:\s+for)?|look(?:\s+for|\s+up)?|locate|where(?:'s|\s+is|\s+are|\s+did)|list|what(?:'s|\s+is)\s+in|"
    r"summari[sz]e|read|open)\b\s+\S+(?:\s+\S+)+", re.I)

_REFERENTLESS = re.compile(
    r"^\W*(?:(?:ok|okay|so|and|hey|iris|please|just)\W+)*"
    r"(?:make|improve|fix|polish|rewrite|redo|shorten|lengthen|expand|clean\s+up|tidy\s+up|enhance|upgrade|do)\s+"
    r"(?:it|that|this|them|those|these|that\s+one|this\s+one)"
    r"(?:\s+(?:a\s+(?:bit|little)\s+)?(?:better|worse|nicer|bigger|smaller|faster|slower|shorter|longer|cleaner|"
    r"stronger|simpler|clearer|prettier|good|great|again|up|now|please|right|properly))*\W*$", re.I)
_OWN_CAMERA = re.compile(
    r"^\W*(?:(?:ok|okay|so|and|hey|iris|please|can\s+you|could\s+you)\W+)*"
    r"(?:pull\s+up|show(?:\s+me)?|open|bring\s+up|check|display|let\s+me\s+see|see|view|watch|load|put\s+up)\s+"
    r"(?:me\s+)?(?:my|the|all\s+(?:of\s+)?my|all\s+the)\s+"
    r"(?:(?:security|home|house|front\s+door|doorbell|ring|nest|wyze|baby|backyard|garage|door|indoor|outdoor)\s+)?"
    r"(?:cameras?|cams?|webcams?|camera\s+feeds?|cam\s+feeds?)(?:\s+(?:please|now))?\W*$", re.I)


def _user_turns(history: list[dict] | None, n: int = 3) -> list[str]:
    out = [str(m.get("content") or "") for m in (history or []) if m.get("role") == "user"]
    return out[-n:]


def references_files(goal: str, history: list[dict] | None = None) -> bool:
    """True when the request (or one of the owner's last three messages) names files/folders/photos/paths, or states a
    search of its own. Only the OWNER's words count: IRIS's own earlier replies never license a later roam."""
    texts = [goal or "", *_user_turns(history)]
    return any(_FILE_REF.search(t) or _SEARCH_INTENT.search(t) for t in texts)


def is_referentless_edit(text: str) -> bool:
    t = (text or "").strip()
    return 0 < len(t) <= 80 and bool(_REFERENTLESS.match(t))


_REFERENT_PARTS = re.compile(
    r"^\W*(?:(?:ok|okay|so|and|hey|iris|please|just)\W+)*(make|improve|fix|polish|rewrite|redo|shorten|lengthen|expand|"
    r"clean\s+up|tidy\s+up|enhance|upgrade|do)\s+(?:it|that|this|them|those|these|that\s+one|this\s+one)\s*(.*?)\W*$", re.I)


def referent_question(text: str) -> str:
    """The ONE specific question for a referent-less edit: "Make it better" -> "Make what better?"."""
    m = _REFERENT_PARTS.match((text or "").strip())
    if not m:
        return "What should I change?"
    verb, rest = m.group(1).lower(), m.group(2).strip().lower()
    return f"{verb.capitalize()} what{(' ' + rest) if rest else ''}?"


def is_own_camera_request(text: str) -> bool:
    t = (text or "").strip()
    return 0 < len(t) <= 80 and bool(_OWN_CAMERA.match(t))


_ASK = ("this request does not mention any files, folders, photos or documents, so I will not go through boss's "
        "folders to guess what it means. Do not call file, photo or search tools for it. If the request is unclear, ask "
        "ONE short, specific question (for example 'Make what better?') and stop; if it needs a capability you do not "
        "have, say so plainly in one line.")


def check(tool: str, args: dict, goal: str, history: list[dict] | None = None, *, attended_user: bool = True) -> str | None:
    """An error string when ``tool`` would roam the owner's files for a request that gives no reason to, else None."""
    if tool not in GUARDED or not attended_user:
        return None
    if references_files(goal, history):
        return None
    if tool in READ_TOOLS:
        path = str((args or {}).get("path") or "").replace("\\", "/").strip().lower()
        base = path.rsplit("/", 1)[-1]
        said = " ".join([goal or "", *_user_turns(history)]).replace("\\", "/").lower()
        if path and (path in said or (base and base in said)):
            return None
    return _ASK
