"""Obsidian-style notes vault: a local folder of Markdown files. No network, ever (egress class: local).

Safety
* The vault folder is chosen by the USER (env ``IRIS_NOTES_VAULT`` or ``set_vault``/the config file), never by the
  model. Every note path the model supplies is vault-relative and validated lexically AND on disk: no absolute or
  drive paths, no ``..``, no hidden folders (``.obsidian``, ``.git``, ``.trash``, ``.iris-backups``), no Windows
  alias spellings (ADS ``:``, trailing dot/space, reserved device names, 8.3 ``~1`` names), only ``.md`` files,
  and every existing component must be a real directory/file (symlinks and junctions are refused). The resolved
  path must stay inside the resolved vault.
* Size caps everywhere (read, search scan, append, create, update); at most ``MAX_FILES`` files are indexed.
* Writes: append/create add content; update replaces a note and keeps a backup under ``.iris-backups/``.
* Note text is the user's own, but may contain pasted web text, so results are flagged untrusted, source 'file'.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import unicodedata
from collections import deque
from datetime import date, datetime
from pathlib import Path, PurePosixPath

from hub import paths
from hub.tools.web_fetch import clean_echo, mark_untrusted

log = logging.getLogger("iris.connectors.notes")

MAX_FILES = 5000
MAX_INDEX_FILE = 2_000_000          # bigger files are skipped by search/backlinks
MAX_READ_CHARS = 30_000
MAX_APPEND = 20_000
MAX_NOTE = 100_000
MAX_DEPTH = 8
MAX_PATH = 300
WRITES_PER_HOUR = 60
BACKUP_DIR = ".iris-backups"
DEFAULT_CONFIG = {"vault": "", "standing_write_folders": [], "daily_folder": "Daily"}
CONFIG_PATH: Path | None = None      # tests override; default <data_dir>/notes_vault.json

_RESERVED = frozenset({"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
                       *(f"lpt{i}" for i in range(1, 10))})
_BAD_CHARS = re.compile(r'[<>"|?*\x00-\x1f]')
_SHORT = re.compile(r"~\d")
_WIKILINK = re.compile(r"!?\[\[([^\[\]|#\n]{1,200})(?:#[^\[\]|\n]*)?(?:\|[^\[\]\n]*)?\]\]")
_TAG = re.compile(r"(?<![\w/&#])#([A-Za-z][\w/-]{0,60})")
_FENCE = re.compile(r"```.*?```|`[^`\n]*`", re.DOTALL)
_recent_writes: deque[float] = deque()
_now = time.monotonic
_clock = datetime.now                 # injectable
_index_cache: dict = {}


class NotesError(Exception):
    """Expected failure; the message is shown to the model."""


# --------------------------------------------------------------------------- config
def config_path() -> Path:
    return CONFIG_PATH or (paths.data_dir() / "notes_vault.json")


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    try:
        data = json.loads(config_path().read_text(encoding="utf-8"))
        if isinstance(data, dict):
            cfg.update({k: data[k] for k in DEFAULT_CONFIG if k in data})
    except (OSError, ValueError):
        pass
    env = os.environ.get("IRIS_NOTES_VAULT", "").strip()
    if env:
        cfg["vault"] = env
    return cfg


def save_config(cfg: dict) -> None:
    clean = {k: cfg.get(k, DEFAULT_CONFIG[k]) for k in DEFAULT_CONFIG}
    p = config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(clean, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def set_vault(path: str, standing_write_folders: list[str] | None = None, daily_folder: str | None = None) -> dict:
    """For the Settings UI / admin API (NOT a model tool). Validates the folder; returns the saved config."""
    p = Path(os.path.expanduser(str(path))).resolve()
    if not p.is_dir():
        raise NotesError("that folder does not exist")
    if len(p.parts) < 3 or p == Path.home().resolve() or p.parent == p:
        raise NotesError("choose a dedicated notes folder, not a drive root or your home folder")
    cfg = load_config()
    cfg["vault"] = str(p)
    if standing_write_folders is not None:
        cfg["standing_write_folders"] = [f for f in (_norm_folder(x) for x in standing_write_folders) if f]
    if daily_folder is not None:
        cfg["daily_folder"] = _norm_folder(daily_folder) or "Daily"
    save_config(cfg)
    return cfg


def _norm_folder(raw: object) -> str:
    parts = _lex_parts(str(raw or "").strip().strip("/\\"), allow_md=False)
    return "/".join(parts) if parts else ""


def vault_root() -> Path:
    v = load_config()["vault"]
    if not v:
        raise NotesError("no notes vault is configured; the user sets it in Settings or with IRIS_NOTES_VAULT")
    root = Path(v)
    if not root.is_dir():
        raise NotesError("the configured notes vault folder does not exist")
    if _is_link(root):
        raise NotesError("the notes vault folder must not be a link")
    return root.resolve()


# --------------------------------------------------------------------------- paths
def _is_link(p: Path) -> bool:
    try:
        return p.is_symlink() or (hasattr(p, "is_junction") and p.is_junction())
    except OSError:
        return True


def _lex_parts(raw: str, *, allow_md: bool = True) -> list[str] | None:
    """Lexical validation. Returns the path parts, or None when unacceptable."""
    if not isinstance(raw, str) or not raw.strip() or len(raw) > MAX_PATH or "\x00" in raw:
        return None
    s = raw.strip().replace("\\", "/")
    if s.startswith("/") or ":" in s or s.startswith("//"):
        return None
    parts = [p for p in s.split("/") if p not in ("", ".")]
    if not parts or len(parts) > MAX_DEPTH:
        return None
    for p in parts:
        if p == ".." or p.startswith(".") or p.endswith((".", " ")) or _BAD_CHARS.search(p) or _SHORT.search(p):
            return None
        if p.split(".")[0].lower() in _RESERVED or len(p) > 120:
            return None
    return parts


def note_parts(raw: object, *, add_ext: bool = True) -> list[str]:
    parts = _lex_parts(raw) if isinstance(raw, str) else None
    if parts is None:
        raise NotesError("path must be a note path inside the vault, like 'Projects/Idea' "
                         "(no '..', drive letters, hidden folders or special names)")
    last = parts[-1]
    if last.lower().endswith(".md"):
        return parts
    ext = re.search(r"\.([A-Za-z0-9]{1,5})$", last)
    if ext and not ext.group(1).isdigit():
        raise NotesError("only Markdown (.md) notes are supported")
    if not add_ext:
        raise NotesError("only Markdown (.md) notes are supported")
    parts[-1] = last + ".md"
    return parts


def resolve(raw: object, *, must_exist: bool, add_ext: bool = True) -> tuple[Path, Path, list[str]]:
    """(vault root, absolute note path, parts). Refuses links, escapes, hidden folders."""
    parts = note_parts(raw, add_ext=add_ext)
    root = vault_root()
    walk = root
    for part in parts:
        walk = walk / part
        if os.path.lexists(walk) and _is_link(walk):
            raise NotesError("a link (symlink/junction) inside the vault is not followed")
    real = Path(os.path.realpath(walk))
    try:
        real.relative_to(root)
    except ValueError:
        raise NotesError("path escapes the vault") from None
    if must_exist and not walk.is_file():
        raise NotesError(f"note not found: {'/'.join(parts)}")
    return root, walk, parts


def _rel(root: Path, p: Path) -> str:
    return p.relative_to(root).as_posix()


# --------------------------------------------------------------------------- parsing
def split_front_matter(text: str) -> tuple[dict, str]:
    if not text.startswith("---"):
        return {}, text
    m = re.match(r"---[ \t]*\r?\n(.*?)\r?\n(?:---|\.\.\.)[ \t]*(?:\r?\n|$)", text[:12_000], re.DOTALL)
    if not m:
        return {}, text
    fm: dict = {}
    key = None
    for line in m.group(1).splitlines()[:100]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        item = re.match(r"^\s+-\s+(.*)$", line)
        if item and key is not None:
            fm.setdefault(key, [])
            if isinstance(fm[key], list):
                fm[key].append(_scalar(item.group(1)))
            continue
        kv = re.match(r"^([\w.-]{1,40}):\s*(.*)$", line)
        if not kv:
            continue
        key, val = kv.group(1).lower(), kv.group(2).strip()
        if val.startswith("[") and val.endswith("]"):
            fm[key] = [_scalar(x) for x in val[1:-1].split(",") if x.strip()]
        elif val == "":
            fm[key] = []
        else:
            fm[key] = _scalar(val)
    return fm, text[m.end():]


def _scalar(v: str) -> str:
    return clean_echo(v.strip().strip("'\""), 200)


def parse_note(text: str) -> dict:
    fm, body = split_front_matter(text)
    plain = _FENCE.sub(" ", body)
    tags = set()
    raw_tags = fm.get("tags", fm.get("tag", []))
    for t in (raw_tags if isinstance(raw_tags, list) else re.split(r"[,\s]+", str(raw_tags))):
        t = str(t).lstrip("#").strip()
        if t:
            tags.add(t)
    tags.update(_TAG.findall(plain))
    links = []
    for m in _WIKILINK.finditer(plain):
        t = m.group(1).strip()
        if t and t not in links:
            links.append(t)
    title = fm.get("title") if isinstance(fm.get("title"), str) else ""
    if not title:
        h = re.search(r"^#\s+(.+)$", body, re.MULTILINE)
        title = h.group(1).strip() if h else ""
    return {"fm": fm, "body": body, "tags": sorted(tags)[:50], "links": links[:200], "title": clean_echo(title, 120)}


# --------------------------------------------------------------------------- index
def _walk(root: Path):
    n = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dp = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and not _is_link(dp / d))
        for fn in sorted(filenames):
            if fn.startswith(".") or not fn.lower().endswith(".md"):
                continue
            p = dp / fn
            if _is_link(p):
                continue
            n += 1
            if n > MAX_FILES:
                return
            yield p


def _load_index(root: Path) -> list[dict]:
    """Parsed notes (cached per file by mtime/size)."""
    out = []
    for p in _walk(root):
        try:
            st = p.stat()
        except OSError:
            continue
        if st.st_size > MAX_INDEX_FILE:
            continue
        key = (str(p), st.st_mtime_ns, st.st_size)
        ent = _index_cache.get(key)
        if ent is None:
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            ent = parse_note(text)
            ent.update(path=_rel(root, p), stem=p.stem.lower(), mtime=st.st_mtime)
            if len(_index_cache) > 20_000:
                _index_cache.clear()
            _index_cache[key] = ent
        out.append(ent)
    return out


def _resolve_links(index: list[dict]) -> dict[str, set[str]]:
    """note path -> set of note paths it links to (wikilinks resolve by stem, or by relative path)."""
    by_stem: dict[str, list[str]] = {}
    by_path: dict[str, str] = {}
    for n in index:
        by_stem.setdefault(n["stem"], []).append(n["path"])
        by_path[n["path"][:-3].lower()] = n["path"]
    graph = {}
    for n in index:
        tgt: set[str] = set()
        for link in n["links"]:
            k = link.lower().replace("\\", "/").removesuffix(".md")
            if "/" in k:
                if k in by_path:
                    tgt.add(by_path[k])
            else:
                tgt.update(by_stem.get(k, []))
        tgt.discard(n["path"])
        graph[n["path"]] = tgt
    return graph


def _snippet(body: str, terms: list[str], width: int = 160) -> str:
    low = body.lower()
    pos = min((i for i in (low.find(t) for t in terms) if i >= 0), default=0)
    start = max(0, pos - width // 3)
    return clean_echo(re.sub(r"\s+", " ", body[start:start + width]).strip(), width)


# --------------------------------------------------------------------------- read tools
def search(query: object, limit: object = 10, tag: object = None, days: object = None) -> dict:
    root = vault_root()
    q = str(query or "").strip().lower()
    terms = [t for t in re.split(r"\s+", q) if t][:8]
    want_tag = str(tag).lstrip("#").lower() if tag else ""
    if not terms and not want_tag:
        raise NotesError("give a query and/or a tag")
    try:
        lim = max(1, min(int(limit or 10), 25))
    except (TypeError, ValueError):
        lim = 10
    cutoff = None
    if days not in (None, ""):
        try:
            cutoff = time.time() - max(1, min(int(days), 3650)) * 86400
        except (TypeError, ValueError):
            raise NotesError("days must be a number") from None
    hits = []
    for n in _load_index(root):
        if cutoff is not None and n["mtime"] < cutoff:
            continue
        if want_tag and not any(t.lower() == want_tag or t.lower().startswith(want_tag + "/") for t in n["tags"]):
            continue
        hay_title = (n["title"] + " " + n["stem"]).lower()
        hay = n["body"].lower()
        if not all(t in hay or t in hay_title or any(t in tg.lower() for tg in n["tags"]) for t in terms):
            continue
        score = sum(3 * (t in hay_title) + 2 * any(t in tg.lower() for tg in n["tags"]) + min(hay.count(t), 5)
                    for t in terms)
        hits.append((score, n["mtime"], n))
    hits.sort(key=lambda h: (-h[0], -h[1]))
    rows = [{"path": n["path"], "title": n["title"] or n["stem"], "tags": n["tags"][:8],
             "modified": datetime.fromtimestamp(m).strftime("%Y-%m-%d"), "snippet": _snippet(n["body"], terms)}
            for _s, m, n in hits[:lim]]
    return mark_untrusted({"ok": True, "query": clean_echo(q, 80), "results": rows, "total": len(hits),
                           "truncated": len(hits) > lim}, source="file")


def backlinks_of(path: str, index: list[dict] | None = None) -> list[str]:
    root = vault_root()
    index = index if index is not None else _load_index(root)
    graph = _resolve_links(index)
    return sorted(p for p, tg in graph.items() if path in tg)


def read(path: object, max_chars: object = None) -> dict:
    root, p, parts = resolve(path, must_exist=True)
    try:
        lim = max(500, min(int(max_chars or 8000), MAX_READ_CHARS))
    except (TypeError, ValueError):
        lim = 8000
    size = p.stat().st_size
    if size > MAX_INDEX_FILE * 2:
        raise NotesError("that note is too large to read")
    text = p.read_text(encoding="utf-8", errors="replace")
    info = parse_note(text)
    rel = "/".join(parts)
    index = _load_index(root)
    graph = _resolve_links(index)
    back = sorted(q for q, tg in graph.items() if rel in tg)
    return mark_untrusted({"ok": True, "path": rel, "title": info["title"] or p.stem, "frontmatter": info["fm"],
                           "tags": info["tags"], "links_to": sorted(graph.get(rel, set()))[:50],
                           "backlinks": back[:30], "content": text[:lim], "truncated": len(text) > lim},
                          source="file")


def backlinks(path: object) -> dict:
    _root, _p, parts = resolve(path, must_exist=True)
    rel = "/".join(parts)
    back = backlinks_of(rel)
    return mark_untrusted({"ok": True, "path": rel, "backlinks": back[:50], "count": len(back)}, source="file")


# --------------------------------------------------------------------------- write tools
def _rate_ok() -> bool:
    t = _now()
    while _recent_writes and t - _recent_writes[0] > 3600:
        _recent_writes.popleft()
    return len(_recent_writes) < WRITES_PER_HOUR


def _text(value: object, limit: int, what: str = "text") -> str:
    if not isinstance(value, str) or not value.strip():
        raise NotesError(f"{what} is required")
    if "\x00" in value:
        raise NotesError(f"{what} contains a NUL byte")
    if len(value) > limit:
        raise NotesError(f"{what} is too long ({len(value)} characters; max {limit})")
    return value.replace("\r\n", "\n")


def _begin_write() -> None:
    if not _rate_ok():
        raise NotesError(f"note write limit reached ({WRITES_PER_HOUR} per hour)")
    _recent_writes.append(_now())


def _mkdirs(root: Path, p: Path) -> None:
    cur = root
    for part in p.parent.relative_to(root).parts:
        cur = cur / part
        if os.path.lexists(cur):
            if _is_link(cur) or not cur.is_dir():
                raise NotesError("a folder on that path is not a plain folder")
        else:
            cur.mkdir()


def _atomic_write(p: Path, text: str) -> None:
    tmp = p.with_name(p.name + ".iris-tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, p)


def append(path: object, text: object) -> dict:
    t = _text(text, MAX_APPEND)
    root, p, parts = resolve(path, must_exist=True)
    if p.stat().st_size + len(t) > MAX_NOTE * 5:
        raise NotesError("that note is already very large")
    _begin_write()
    existing = p.read_text(encoding="utf-8", errors="replace")
    sep = "" if existing.endswith("\n") or not existing else "\n"
    with open(p, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(sep + t + ("" if t.endswith("\n") else "\n"))
    return {"ok": True, "path": "/".join(parts), "appended_chars": len(t)}


def create(path: object, content: object) -> dict:
    c = _text(content, MAX_NOTE, "content")
    root, p, parts = resolve(path, must_exist=False)
    if os.path.lexists(p):
        raise NotesError(f"note already exists: {'/'.join(parts)} (use notes_append or notes_update)")
    _mkdirs(root, p)
    _begin_write()
    with open(p, "x", encoding="utf-8", newline="\n") as fh:
        fh.write(c if c.endswith("\n") else c + "\n")
    return {"ok": True, "path": "/".join(parts), "created_chars": len(c)}


def update(path: object, content: object) -> dict:
    c = _text(content, MAX_NOTE, "content")
    root, p, parts = resolve(path, must_exist=True)
    _begin_write()
    bdir = root / BACKUP_DIR
    if os.path.lexists(bdir) and (_is_link(bdir) or not bdir.is_dir()):
        raise NotesError("the vault backup folder is not a plain folder")
    bdir.mkdir(exist_ok=True)
    stamp = _clock().strftime("%Y%m%d-%H%M%S")
    backup = bdir / f"{'__'.join(parts)[:-3]}.{stamp}.md"
    backup.write_bytes(p.read_bytes())
    _atomic_write(p, c if c.endswith("\n") else c + "\n")
    return {"ok": True, "path": "/".join(parts), "updated_chars": len(c), "backup": _rel(root, backup)}


def daily_path(day: object = None) -> tuple[str, date]:
    cfg = load_config()
    if day in (None, ""):
        d = _clock().date()
    else:
        try:
            d = datetime.strptime(str(day), "%Y-%m-%d").date()
        except ValueError:
            raise NotesError("date must look like 2026-11-19") from None
    folder = _norm_folder(cfg.get("daily_folder")) or "Daily"
    return f"{folder}/{d.isoformat()}.md", d


def daily_append(text: object, day: object = None) -> dict:
    t = _text(text, 2000)
    path, d = daily_path(day)
    root, p, parts = resolve(path, must_exist=False)
    stamp = _clock().strftime("%H:%M")
    lines = t.strip().split("\n")
    entry = f"- {stamp} {lines[0]}" + "".join(f"\n  {ln}" for ln in lines[1:]) + "\n"
    if os.path.lexists(p):
        return append(path, entry)
    _mkdirs(root, p)
    _begin_write()
    with open(p, "x", encoding="utf-8", newline="\n") as fh:
        fh.write(f"# {d.isoformat()}\n\n{entry}")
    return {"ok": True, "path": "/".join(parts), "created": True, "appended_chars": len(t)}


# --------------------------------------------------------------------------- policy
def in_standing_folder(rel_parts: list[str], cfg: dict | None = None) -> bool:
    cfg = cfg or load_config()
    folders = [f.lower().split("/") for f in cfg.get("standing_write_folders") or []]
    low = [x.lower() for x in rel_parts[:-1]]               # the file's folders
    return any(f and low[:len(f)] == f for f in folders)


def standing_permits(tool: str, args: dict) -> bool:
    """True when this write is inside a user-designated inbox folder with a standing permission. Never true for
    notes_update (overwriting asks always) and never when the path is unacceptable."""
    if tool not in ("notes_append", "notes_create", "notes_daily_append"):
        return False
    try:
        if tool == "notes_daily_append":
            path, _d = daily_path((args or {}).get("date"))
        else:
            path = (args or {}).get("path")
        parts = note_parts(path)
    except NotesError:
        return False
    return in_standing_folder(parts)


def assess(tool: str, args: dict) -> tuple[str, str] | None:
    if tool == "notes_update":
        return "destructive", "replaces an existing note (a backup copy is kept in .iris-backups)"
    if tool in ("notes_append", "notes_create", "notes_daily_append"):
        if standing_permits(tool, args):
            return None
        return "destructive", "changes your notes outside the folder you allowed IRIS to write to without asking"
    return None


_ESC = {"\\": "\\\\", "\n": "\\n", "\r": "\\r", "\t": "\\t"}
_INVISIBLE = frozenset({"Cc", "Cf", "Zl", "Zp", "Zs", "Cs", "Co", "Cn"})


def visible(text: str) -> str:
    """Show control/bidi/zero-width characters as tokens (\\n, \\x1b, \\u{202e}); nothing is truncated."""
    out = []
    for ch in text:
        o = ord(ch)
        if ch in _ESC:
            out.append(_ESC[ch])
        elif o < 32 or o == 127:
            out.append(f"\\x{o:02x}")
        elif ch != " " and unicodedata.category(ch) in _INVISIBLE:
            out.append(f"\\u{{{o:04x}}}")
        else:
            out.append(ch)
    return "".join(out)


def summarize(tool: str, args: dict) -> str:
    a = args if isinstance(args, dict) else {}
    if tool == "notes_daily_append":
        try:
            target = daily_path(a.get("date"))[0]
        except NotesError as e:
            return f"add to the daily note (invalid: {visible(str(e))})"
        return f"Add to daily note {visible(target)}:\n" + visible(str(a.get("text") or ""))
    verb = {"notes_append": "Append to note", "notes_create": "Create note", "notes_update": "REPLACE the whole note"}.get(tool, tool)
    body = a.get("text") if tool == "notes_append" else a.get("content")
    return f"{verb} {visible(str(a.get('path') or ''))}\nText (complete):\n{visible(str(body or ''))}"


def log_summary(tool: str, args: dict) -> str:
    a = args if isinstance(args, dict) else {}
    body = a.get("text") or a.get("content") or ""
    return f"{tool} {clean_echo(a.get('path') or '', 100)} ({len(body) if isinstance(body, str) else 0} chars)"


def loggable_args(args: dict) -> dict:
    out = dict(args) if isinstance(args, dict) else {}
    for k in ("text", "content"):
        if isinstance(out.get(k), str):
            out[k] = f"[{len(out[k])} chars]"
    return out


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]
