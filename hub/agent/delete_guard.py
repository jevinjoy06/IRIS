"""FQ-4: keep a delete aimed at what the user named, and do not re-ask a declined delete.

Two failure modes seen with gpt-oss:
  * "Delete .../blue_report.txt" -> the model called ``file_delete`` on an earlier target (doomed.txt).
  * After the user declined a ``file_delete`` card, an unrelated later request made the model issue the
    same ``file_delete`` again.

The confirmation card already shows the real target, so nothing wrong was ever deleted; this guard
stops the wrong call before it raises a card at all. It is a pure function of (tool, args, the
user's current request, this session's declines), so it can be tested with no model.
"""
from __future__ import annotations

import re
from collections import OrderedDict

GUARDED = ("file_delete",)

# a whitespace-delimited word that ends in a short file extension
_EXT = re.compile(r"\.[A-Za-z0-9]{1,8}$")

_declined: "OrderedDict[str, set[str]]" = OrderedDict()
_MAX_SESSIONS = 64


def _norm(path: object) -> str:
    return str(path or "").strip().strip("\"'").replace("\\", "/").rstrip("/").lower()


def _base(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def names_target(goal: str, target: object) -> bool:
    """True if the user's request mentions this target (full path or its file name), case-insensitively."""
    t = _norm(target)
    g = (goal or "").replace("\\", "/").lower()
    return bool(t) and (t in g or _base(t) in g)


def _named_files(goal: str) -> list[str]:
    out = []
    for word in (goal or "").replace("\\", "/").split():
        word = word.strip("\"'`()[]<>,;:!?").rstrip(".").lower()
        b = _base(word)
        if _EXT.search(b) and not b.startswith(".") and b not in out:
            out.append(b)
    return out


def record_decline(session_id: str | None, tool: str, args: dict) -> None:
    if not session_id or tool not in GUARDED:
        return
    t = _norm(args.get("path"))
    if t:
        _declined.setdefault(session_id, set()).add(t)
        _declined.move_to_end(session_id)
        while len(_declined) > _MAX_SESSIONS:
            _declined.popitem(last=False)


def forget(session_id: str | None, tool: str, args: dict) -> None:
    """A delete the user then approved and that ran clears the decline."""
    if session_id in _declined:
        _declined[session_id].discard(_norm(args.get("path")))


def reset(session_id: str | None = None) -> None:
    if session_id is None:
        _declined.clear()
    else:
        _declined.pop(session_id, None)


def check(session_id: str | None, tool: str, args: dict, goal: str) -> str | None:
    """None to proceed; otherwise the error string handed back to the model instead of running the call."""
    if tool not in GUARDED:
        return None
    target = args.get("path")
    if _norm(target) in _declined.get(session_id or "", ()) and not names_target(goal, target):
        return (f"not run: the user already declined deleting '{target}' earlier in this conversation and "
                "this request does not ask for it again. Do not retry it; carry on with what the user "
                "actually asked.")
    named = _named_files(goal)
    if named and not names_target(goal, target):
        return (f"not run: the user asked about {', '.join(repr(n) for n in named)} but this call targets "
                f"'{target}'. Use exactly the file name the user gave.")
    return None
