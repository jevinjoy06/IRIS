"""R2-15 K1: owner skill manifest (declarative: phrases + slots + steps + snippet + permissions). No code skills.

``validate(raw)`` returns a cleaned manifest or raises ``ManifestError`` (message safe to show the owner). The schema
is strict: any key it does not know is refused, so a manifest cannot smuggle in ``auto_approve``, ``risk``, standing
grants or anything else that would widen what the owner approved. What it can do is only:

* ``steps``: the scenes ``{tool, args}`` shape over tools that exist (never scene/skill/ask_user tools); ``args``
  may use ``{slot}`` placeholders; every step still passes the risk gate when it runs (K2), a skill never lowers it.
* ``permissions``: HONEST declarations that are checked against the steps, not trusted. ``egress`` may not be lower
  than what the steps' tools actually do; every step tool's domain must be declared; every path a step touches
  must sit inside a declared absolute root (no ``..``, no drive/home/system root as a root).
* ``snippet`` (<= 500 chars): owner text appended to triage only when a phrase triggers; it may not name a tool
  that is not one of the manifest's own steps.
"""
from __future__ import annotations

import json
import re

MAX_STEPS = 12
MAX_ARGS_CHARS = 2000
MAX_PHRASES = 8
MAX_PHRASE = 80
MAX_SLOTS = 6
MAX_SNIPPET = 500
MAX_PATH_ROOTS = 5
MAX_TEXT = 200
SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
SLOT_NAME = re.compile(r"^[a-z][a-z0-9_]{0,19}$")
PLACEHOLDER = re.compile(r"\{([A-Za-z0-9_]*)\}")
SLOT_TYPES = ("text", "number", "date", "choice")
EGRESS = ("local", "cloud")
DOMAINS = ("calendar", "tasks", "mail", "notes", "files", "web", "study", "device")
TOP_KEYS = {"name", "title", "description", "phrases", "slots", "steps", "snippet", "permissions"}
SLOT_KEYS = {"type", "required", "choices", "default", "label"}
PERM_KEYS = {"domains", "paths", "egress"}
_PATH_ARG_KEYS = {"path", "paths", "src", "dst", "source", "destination", "file", "folder", "directory", "dir",
                  "from", "to", "target", "output", "dest", "zip", "archive"}
_FORBIDDEN_PREFIXES = ("scene_", "skill__")
_FORBIDDEN_TOOLS = frozenset({"ask_user"})
_SYSTEM_DIRS = {"windows", "program files", "program files (x86)", "programdata", "etc", "usr", "bin", "var", "root",
                "system32", "sys", "proc", "boot"}
_HOME_PARENTS = {"users", "home"}  # <home parent>/<name> is somebody's whole home folder: too broad
_WORD = re.compile(r"[a-z][a-z0-9_]{2,}")


class ManifestError(ValueError):
    """A refused manifest; the message is safe to show the owner."""


def _norm_phrase(text: object) -> str:
    t = re.sub(r"[^\w\s]", " ", str(text or "").lower().replace("_", " "))
    return " ".join(t.split())


def tool_domain(tool: str) -> str:
    for prefixes, dom in ((("gcal_", "ms_cal_", "calendar_"), "calendar"), (("gtasks_", "ms_todo_"), "tasks"),
                          (("gmail_", "ms_mail_", "email_", "mail_"), "mail"), (("notes_",), "notes"),
                          (("file_", "zip_", "docs_", "pdf_", "find_duplicates"), "files"),
                          (("web_", "http_request", "research_", "github"), "web"),
                          (("course_", "cards_", "quiz_", "study_", "canvas_"), "study")):
        if tool.startswith(prefixes):
            return dom
    return "device"


def _egress_of(tools: set[str]) -> str:
    from hub.connectors import egress
    return "local" if all(egress.egress_class(t) == "local" for t in tools) else "cloud"


def _known(tools: frozenset[str] | None) -> frozenset[str]:
    if tools is not None:
        return tools
    from hub.scenes import store
    return store.known_tools()


def _strict(d: object, allowed: set[str], what: str) -> dict:
    if not isinstance(d, dict):
        raise ManifestError(f"{what} must be a mapping")
    extra = set(d) - allowed
    if extra:
        raise ManifestError(f"{what}: unknown key {sorted(map(str, extra))[0]!r} (skills cannot add anything the "
                            f"review screen does not show)")
    return d


def _text(v: object, what: str, limit: int = MAX_TEXT, required: bool = True) -> str:
    if v is None and not required:
        return ""
    if not isinstance(v, str) or (required and not v.strip()):
        raise ManifestError(f"{what} must be text" + (" and cannot be empty" if required else ""))
    if len(v) > limit:
        raise ManifestError(f"{what} is too long (max {limit} characters)")
    if re.search(r"[\x00-\x08\x0b-\x1f\x7f]", v):
        raise ManifestError(f"{what} contains control characters")
    return v.strip()


# ------------------------------------------------------------------ paths
def _is_windows_path(p: str) -> bool:
    return bool(re.match(r"^[A-Za-z]:[\\/]", p)) or p.startswith("\\\\")


def _canon(p: str) -> list[str] | None:
    """Lower-cased path components of an absolute path, or None when it is not absolute / has odd parts."""
    s = p.replace("\\", "/")
    m = re.match(r"^([A-Za-z]):/", s)
    drive = ""
    if m:
        drive, s = m[1].lower() + ":", s[2:]
    elif not s.startswith("/"):
        return None
    parts = [x for x in s.split("/") if x not in ("", ".")]
    if ".." in parts or any(":" in x or x.endswith((" ", ".")) for x in parts):
        return None
    return ([drive] if drive else []) + [x.lower() for x in parts]


def _check_root(root: object) -> list[str]:
    r = _text(root, "a permissions path", 260)
    parts = _canon(r)
    if parts is None:
        raise ManifestError(f"permissions path {r!r} must be an absolute folder with no '..'")
    body = [x for x in parts if not x.endswith(":")]
    if len(body) < 1 or body[0] in _SYSTEM_DIRS or (body[0] in _HOME_PARENTS and len(body) < 3):
        raise ManifestError(f"permissions path {r!r} is too broad: name a specific folder")
    return parts


def _inside(parts: list[str], roots: list[list[str]]) -> bool:
    return any(parts[:len(r)] == r and len(parts) >= len(r) for r in roots)


def _walk_strings(v: object, key: str | None = None):
    """Yield (key, string) for every string inside args."""
    if isinstance(v, str):
        yield key, v
    elif isinstance(v, dict):
        for k, x in v.items():
            yield from _walk_strings(x, str(k))
    elif isinstance(v, list):
        for x in v:
            yield from _walk_strings(x, key)


def _looks_like_path(key: str | None, s: str) -> bool:
    if key is not None and key.lower() in _PATH_ARG_KEYS:
        return True
    return bool(re.match(r"^[A-Za-z]:[\\/]", s) or s.startswith(("/", "\\\\", "~", "..")) or ".." in re.split(r"[\\/]", s))


def _check_path_arg(step_no: int, tool: str, s: str, roots: list[list[str]]) -> None:
    if tool.startswith("notes_"):  # vault-relative: the vault validates and confines these itself
        if ".." in re.split(r"[\\/]", s) or _is_windows_path(s) or s.startswith(("/", "~")):
            raise ManifestError(f"step {step_no}: note path {s!r} must stay inside the vault")
        return
    literal = s.split("{", 1)[0]
    parts = _canon(literal) if literal else None
    if parts is None or ".." in re.split(r"[\\/]", s) or s.startswith("~"):
        raise ManifestError(f"step {step_no}: path {s[:80]!r} is not an absolute path inside a declared folder")
    if "{" in s and not literal.endswith(("/", "\\")):
        raise ManifestError(f"step {step_no}: a slot cannot form part of a folder name in {s[:80]!r}")
    if not _inside(parts, roots):
        raise ManifestError(f"step {step_no}: path {s[:80]!r} is outside the folders this skill declares")


# ------------------------------------------------------------------ validate
def validate(raw: object, folder_name: str | None = None, *, tools: frozenset[str] | None = None) -> dict:
    """Cleaned manifest dict, or ManifestError. ``tools`` overrides the known-tool table (tests)."""
    m = _strict(raw, TOP_KEYS, "the skill")
    name = _text(m.get("name"), "name", 40)
    if not SLUG.match(name):
        raise ManifestError("name must be lower-case letters, digits and dashes (up to 40 characters)")
    if folder_name is not None and name != folder_name:
        raise ManifestError(f"name {name!r} must match its folder name {folder_name!r}")
    out: dict = {"name": name, "title": _text(m.get("title") or name, "title", 60),
                 "description": _text(m.get("description"), "description", 200, required=False)}

    phrases = m.get("phrases")
    if not isinstance(phrases, list) or not 1 <= len(phrases) <= MAX_PHRASES:
        raise ManifestError(f"phrases: give 1 to {MAX_PHRASES} trigger phrases")
    seen: list[str] = []
    for p in phrases:
        n = _norm_phrase(_text(p, "a phrase", MAX_PHRASE))
        if len(n) < 3:
            raise ManifestError("a trigger phrase needs at least 3 letters")
        if n not in seen:
            seen.append(n)
    out["phrases"] = seen

    slots_in = m.get("slots") or {}
    if not isinstance(slots_in, dict) or len(slots_in) > MAX_SLOTS:
        raise ManifestError(f"slots: a mapping of at most {MAX_SLOTS} named slots")
    slots: dict = {}
    for sname, spec in slots_in.items():
        if not isinstance(sname, str) or not SLOT_NAME.match(sname):
            raise ManifestError(f"slot name {str(sname)[:30]!r} must be lower-case letters, digits and underscores")
        spec = _strict(spec if spec is not None else {}, SLOT_KEYS, f"slot {sname}")
        typ = spec.get("type", "text")
        if typ not in SLOT_TYPES:
            raise ManifestError(f"slot {sname}: type must be one of {', '.join(SLOT_TYPES)}")
        s = {"type": typ, "required": bool(spec.get("required", True)), "label": _text(spec.get("label", sname),
                                                                                       f"slot {sname} label", 60)}
        if typ == "choice":
            ch = spec.get("choices")
            if not isinstance(ch, list) or not 2 <= len(ch) <= 12:
                raise ManifestError(f"slot {sname}: a choice slot needs 2 to 12 choices")
            s["choices"] = [_text(c, f"slot {sname} choice", 40) for c in ch]
        if "default" in spec:
            s["default"] = _text(str(spec["default"]), f"slot {sname} default", 100)
        slots[sname] = s
    out["slots"] = slots

    perms = _strict(m.get("permissions") or {}, PERM_KEYS, "permissions")
    domains = perms.get("domains", [])
    if not isinstance(domains, list) or any(d not in DOMAINS for d in domains):
        raise ManifestError(f"permissions.domains must be a list drawn from: {', '.join(DOMAINS)}")
    egress = perms.get("egress", "local")
    if egress not in EGRESS:
        raise ManifestError("permissions.egress must be 'local' or 'cloud'")
    paths_in = perms.get("paths", [])
    if not isinstance(paths_in, list) or len(paths_in) > MAX_PATH_ROOTS:
        raise ManifestError(f"permissions.paths: a list of at most {MAX_PATH_ROOTS} absolute folders")
    roots = [_check_root(p) for p in paths_in]

    known = _known(tools)
    steps_in = m.get("steps")
    if not isinstance(steps_in, list) or not steps_in:
        raise ManifestError("a skill needs at least one step")
    if len(steps_in) > MAX_STEPS:
        raise ManifestError(f"a skill can have at most {MAX_STEPS} steps")
    steps, used = [], set()
    for i, st in enumerate(steps_in, 1):
        st = _strict(st, {"tool", "args"}, f"step {i}")
        tool, args = st.get("tool"), st.get("args", {})
        if not isinstance(tool, str) or tool not in known:
            raise ManifestError(f"step {i}: unknown tool {str(tool)[:40]!r}")
        if tool in _FORBIDDEN_TOOLS or tool.startswith(_FORBIDDEN_PREFIXES):
            raise ManifestError(f"step {i}: {tool} cannot be used inside a skill")
        if not isinstance(args, dict):
            raise ManifestError(f"step {i}: args must be a mapping")
        if "risk" in args:
            raise ManifestError(f"step {i}: do not set 'risk'; the safety gate decides what needs confirming")
        try:
            size = len(json.dumps(args, default=str))
        except (TypeError, ValueError):
            raise ManifestError(f"step {i}: args are not plain data") from None
        if size > MAX_ARGS_CHARS:
            raise ManifestError(f"step {i}: arguments are too large")
        for key, s in _walk_strings(args):
            for ph in PLACEHOLDER.findall(s):
                if ph not in slots:
                    raise ManifestError(f"step {i}: {{{ph}}} is not a declared slot")
            if _looks_like_path(key, s):
                _check_path_arg(i, tool, s, roots)
        if tool_domain(tool) not in domains:
            raise ManifestError(f"step {i}: {tool} needs the {tool_domain(tool)!r} domain, which permissions do not declare")
        used.add(tool)
        steps.append({"tool": tool, "args": args})
    if _egress_of(used) == "cloud" and egress != "cloud":
        raise ManifestError("permissions.egress is 'local' but a step sends data to an outside service; declare 'cloud'")
    out["steps"] = steps
    out["permissions"] = {"domains": sorted(set(domains)), "paths": [str(p) for p in paths_in], "egress": egress}
    unused_slots = [s for s in slots if not any("{" + s + "}" in v for _k, v in _walk_strings(steps))]
    if unused_slots:
        raise ManifestError(f"slot {unused_slots[0]!r} is never used by a step")

    snippet = _text(m.get("snippet"), "snippet", MAX_SNIPPET, required=False)
    for w in set(_WORD.findall(snippet.lower())):
        if w in known and w not in used:
            raise ManifestError(f"snippet mentions the tool {w!r}, which is not one of this skill's steps")
    out["snippet"] = snippet
    return out


def describe_permissions(m: dict) -> list[str]:
    """The permissions in plain words, for the review screen (K3)."""
    p = m["permissions"]
    lines = [f"Uses: {', '.join(p['domains']) or 'nothing outside IRIS'}"]
    lines.append("Sends data to outside services" if p["egress"] == "cloud" else "Stays on this computer")
    if p["paths"]:
        lines.append("Touches files only under: " + "; ".join(p["paths"]))
    lines.append("Steps: " + ", ".join(s["tool"] for s in m["steps"]))
    lines.append("Every step that changes something still asks you first, exactly as if you had typed it.")
    return lines
