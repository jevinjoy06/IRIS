r"""Shape-based protection of the attachment store (TL-02 M1).

The store lives under ONE distinctive root, ``<data dir>/iris_attachments/<16 hex conversation key>/<att_ + 24 hex>.<ext>``
(+ ``.json``). Protecting only the literal root name is not enough: a shell command can reach the files without writing it
(``type hub\*\0*\att_*.txt``, ``dir /s /b att_*``, a bare ``att_...`` id relative to a cwd inside the store). So every
read path asks this module, which recognises the root name, the id shape, the conversation-key shape and the wildcards
that could expand onto any of them, whatever the spelling (case, slashes, ``\\?\``, ``::$DATA``, trailing dots, caret /
quote obfuscation). Only ``hub.attachments`` and the ``attachment_read`` tool may touch the store.

Pure text analysis, stdlib only (it is imported by the gate, the shell classifier and the file tools).
"""
from __future__ import annotations

import fnmatch
import os
import re
import unicodedata

ROOT_NAME = "iris_attachments"
CONV_SAMPLE = "0123456789abcdef"
ATT_STEM = "att_0123456789abcdef01234567"
_EXTS = ("", ".txt", ".md", ".csv", ".png", ".jpg", ".pdf", ".docx", ".xlsx", ".pptx", ".json")
# every name a store entry can have, for matching wildcards against
SAMPLE_NAMES = (ROOT_NAME, CONV_SAMPLE) + tuple(ATT_STEM + e for e in _EXTS)

# the real id grammar is ``att_`` + exactly 24 hex (hub.attachments.ID_RE); a wildcard may stand for any part of it.
# ``att_data`` / ``att_dev.txt`` / ``battery_att_data.txt`` are ordinary names (RR2 R5).
_ATT_RE = re.compile(r"(?:^|[^a-z0-9_])att_(?:[0-9a-f]{24}|[0-9a-f]*[*?\[])")
_CONV_SEG_RE = re.compile(r"(?:^|/)[0-9a-f?]{16}(?:/|$)")
_OBFUSCATION = re.compile(r"[\^`\"'+]")
_WILD = "*?["
_RECURSE = frozenset({"/s", "-recurse", "-r", "/r", "-rec", "-recur"})


def normalise(text: str) -> str:
    t = unicodedata.normalize("NFKC", text).lower().replace("\\", "/")
    t = re.sub(r"/{2,}", "/", t).replace("/?/", "/").replace("/./", "/").replace("::$data", "")
    return t


def _segments(tok: str) -> list[str]:
    return [s.rstrip(". ") or s for s in tok.split("/") if s]


def mentions_store(text: object) -> bool:
    """True when the text names the store root, an attachment id (or ``att_*`` wildcard) or a conversation-key folder."""
    if not isinstance(text, str) or not text:
        return False
    base = normalise(text)
    for t in (base, _OBFUSCATION.sub("", base)):
        t = re.sub(r"/(?:\./)+", "/", t)
        if ROOT_NAME in t or _ATT_RE.search(t) or _CONV_SEG_RE.search(t):
            return True
    return False


def _wild_hits_sample(seg: str) -> bool:
    return any(fnmatch.fnmatchcase(n, seg) for n in SAMPLE_NAMES)


def glob_reaches_store(text: object, *, strict: bool = False) -> bool:
    """True when a wildcard token in ``text`` could expand onto a store folder or file.

    Any segment with a wildcard that matches the root, a conversation key or an attachment name counts. ``strict`` (used
    for commands that auto-run as read-only) also refuses a wildcard in a MIDDLE segment (it can expand into any folder,
    ``hub/*/x``) and the catch-all ``*.*`` under a recursion flag; a plain trailing ``*.ext`` filter stays allowed."""
    if not isinstance(text, str) or not text:
        return False
    base = _OBFUSCATION.sub("", normalise(text))
    recursive = any(t in _RECURSE for t in re.split(r"\s+", base))
    for tok in re.split(r"[\s\"';|&<>=,()]+", base):
        if not tok or not any(c in tok for c in _WILD):
            continue
        segs = _segments(tok)
        for i, seg in enumerate(segs):
            if not any(c in seg for c in _WILD):
                continue
            last = i == len(segs) - 1
            if last and seg.startswith("*."):          # a plain ``*.ext`` filter is not aimed at the store...
                if seg == "*.*" and recursive:           # ...except the catch-all under a recursion flag
                    return True
                continue
            if strict and not last:
                return True
            if _wild_hits_sample(seg):
                return True
    return False


# ---------------------------------------------------------------- recursive / wildcard searches over an ANCESTOR of the store
# RR2 R1: ``findstr /s /i . <data dir>\*.txt`` names neither the store, an id nor a wildcard that hits one, yet the search
# walks into it. Any recursive or wildcard READ whose search root contains the store (the store, the data dir, the hub
# dir, the repo, the profile, the drive root) is therefore not read-only. Searches elsewhere stay read-only.
_READERS = frozenset({"type", "more", "cat", "gc", "get-content", "select-string", "sls", "findstr", "find"})
_RECURSE_FLAGS = _RECURSE | {"-depth"}
_UNIX_FIND = frozenset({"-name", "-iname", "-type", "-maxdepth", "-mindepth", "-size", "-mtime", "-newer"})
_TOKEN_RE = re.compile(r'"[^"]*"|\S+')


def _store_real() -> str | None:
    try:
        from hub import attachments      # lazy: this module is stdlib-only at import time
        return os.path.normcase(os.path.realpath(attachments.store_dir()))
    except Exception:  # noqa: BLE001 - cannot locate the store: the caller fails closed
        return None


def _contains_store(root: str, store: str) -> bool:
    """``root`` is the store, an ancestor of it (so a walk from there reaches it) or lies inside it."""
    r = root.rstrip("\\/") or root
    s = store.rstrip("\\/")
    return r == s or s.startswith(r + os.sep) or r.startswith(s + os.sep) or (len(r) <= 3 and r[1:2] == ":" and s.startswith(r))


def _segment_roots(seg: str, cwd: str) -> tuple[bool, list[str]]:
    """(is a wide read, search roots) for one pipeline segment."""
    toks = [t.strip('"') for t in _TOKEN_RE.findall(seg)]
    if not toks:
        return False, []
    verb, args = toks[0].lower(), toks[1:]
    low = [a.lower() for a in args]
    flags = [a for a in low if re.fullmatch(r"[/-][a-z?][\w:?-]*", a) or a.startswith("/c:")]
    recursive = (any(f in _RECURSE_FLAGS for f in flags) or verb == "tree"
                 or (verb == "find" and any(f in _UNIX_FIND for f in flags)))
    pos: list[str] = []
    skip_next = False
    for a, la in zip(args, low):
        if skip_next:
            skip_next = False
            continue
        if la in ("-pattern", "-p") and verb in ("select-string", "sls"):
            skip_next = True              # the search pattern is not a path
            continue
        if la in flags:
            continue
        pos.append(a)
    if verb == "findstr" and not any(f.startswith("/c:") for f in flags) and pos:
        pos = pos[1:]                      # first bare word is the pattern
    elif verb in ("select-string", "sls") and "-pattern" not in low and pos:
        pos = pos[1:]
    elif verb == "find" and not any(f in _UNIX_FIND for f in flags) and pos:
        pos = pos[1:]
    wild = [t for t in pos if any(c in t for c in _WILD)]
    if not (recursive or (verb in _READERS and wild)):
        return False, []
    roots: list[str] = []
    relative = not pos
    for t in pos:
        norm = t.replace("\\", "/")
        segs = norm.split("/")
        head: list[str] = []
        for sg in segs:
            if any(c in sg for c in _WILD):
                break
            head.append(sg)
        base = "/".join(head)
        has_wild = len(head) != len(segs)
        if has_wild:
            base = base or ("/" if norm.startswith("/") else "")
        if not os.path.isabs(base or "x"):
            relative = True
        roots.append(os.path.abspath(os.path.join(cwd, base)) if base else cwd)
        if not has_wild and not recursive:
            roots.pop()                    # a plain file/dir argument of a non-recursive command reaches nothing else
    if recursive and relative:
        roots.append(cwd)                  # ``findstr /s x file.txt`` walks the working directory tree
    return True, roots


def search_reaches_store(command: object, cwd: object = None) -> bool:
    """True when a recursive search or a wildcard read in ``command`` is rooted at the attachment store or an ancestor
    of it (RR2 R1). ``cwd`` is the working directory relative paths resolve against (default: the process cwd)."""
    if not isinstance(command, str) or not command:
        return False
    try:
        base = cwd if isinstance(cwd, str) and cwd else os.getcwd()
        work = os.path.normcase(os.path.realpath(base))
        store = _store_real()
        for seg in command.split("|"):
            wide, roots = _segment_roots(seg, work)
            if not wide:
                continue
            if store is None:
                return True
            for r in roots:
                if _contains_store(os.path.normcase(os.path.realpath(r)), store):
                    return True
        return False
    except Exception:  # noqa: BLE001 - classifier trouble fails closed (needs approval)
        return True


def blocks_read_only(command: object, cwd: object = None) -> bool:
    """A shell command that must NOT auto-run as read-only: it mentions the store, a wildcard can reach it, or a recursive
    / wildcard read is rooted at the store or one of its ancestors."""
    return mentions_store(command) or glob_reaches_store(command, strict=True) or search_reaches_store(command, cwd)
