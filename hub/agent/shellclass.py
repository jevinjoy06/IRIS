"""Strict read-only classifier for Windows cmd / PowerShell command strings.

``is_read_only(cmd)`` answers one question: can this string be treated as a
harmless look-around (list, read, search, query) that cannot change the machine,
send anything out, or run something else? The answer is True only when ALL of:

* the string is plain printable ASCII (no unicode lookalikes or dashes, no
  control chars);
* it contains none of the shell metacharacters that chain, redirect, expand or
  escape (``& ; < > ` $ ^ % ( ) { } ! @`` and newlines) -- even inside quotes,
  because quote handling differs between cmd and PowerShell and we do not try to
  out-parse either;
* it is a single simple command whose verb (first word, bare, no quotes) is on a
  small allowlist of readers, optionally followed by ``|`` filters from a second
  allowlist (findstr, Select-String, more, sort, ...);
* EVERY token starting with ``-`` or ``/`` is an EXACT, full-name parameter on
  that verb's own allowlist (``VERB_PARAMS``). We never expand PowerShell's
  unique-prefix abbreviations or aliases: ``-Out``, ``-cn``, ``-Comp`` simply are
  not on the list. Quotes may only wrap a whole non-flag token (``"C:\\My Dir"``);
  a quote next to or inside a flag-like token (``"-OutFile"``, ``-"Path"``) fails;
* no path token is a UNC / device / URL path once every ``/`` is read as ``\\``.

Everything doubtful is NOT read-only. A False result just means "treat it like
any other command" (the normal risk gate and, under taint, a confirmation); it
never means the command is dangerous.
"""
from __future__ import annotations

import fnmatch
import os
import re

MAX_LEN = 600
MAX_SECRET_SCAN = 2000
from hub import net_guard, store_guard

# Chain, redirect, expand a variable, escape, or build a script block. ``|`` is
# handled separately (pure filters only).
# ``'`` is forbidden too: execute_command runs under cmd.exe (create_subprocess_shell
# / shell=True), where a single quote is a LITERAL character, not a quote, so
# PowerShell-style 'strings' would be parsed differently by cmd than by us.
_FORBIDDEN_CHARS = frozenset("&;<>`$^%(){}!@'\r\n\t\x00")

_PATH_PARAMS = {"-path", "-literalpath"}
_GCI = _PATH_PARAMS | {"-filter", "-include", "-exclude", "-recurse", "-depth", "-force",
                       "-name", "-file", "-directory", "-hidden", "-readonly", "-system"}
_DIR_CMD = {"/b", "/s", "/w", "/l", "/q", "/n", "/x", "/4", "/d", "/c", "/-c",
            "/a", "/ad", "/a-d", "/ah", "/a-h", "/a:d", "/a:-d", "/a:h", "/a:-h",
            "/o:n", "/o:-n", "/o:d", "/o:-d", "/o:s", "/o:-s", "/o:e", "/o:-e",
            "/on", "/od", "/os", "/oe"}
_SELECT_OBJ = {"-first", "-last", "-skip", "-property", "-unique", "-expandproperty"}
_SORT_OBJ = {"-property", "-descending", "-unique"}
_MEASURE = {"-line", "-word", "-character", "-property", "-sum", "-average", "-maximum", "-minimum"}
_FMT = {"-autosize", "-property", "-wrap"}
_FINDSTR = {"/s", "/i", "/n", "/m", "/r", "/l", "/v", "/b", "/e", "/x", "/p"}  # + /c:"text" below
_SELSTR = _PATH_PARAMS | {"-pattern", "-simplematch", "-casesensitive", "-list", "-context",
                          "-notmatch", "-include", "-exclude", "-allmatches", "-quiet",
                          "-encoding"}
_GC = _PATH_PARAMS | {"-totalcount", "-tail", "-head", "-raw", "-encoding"}
# Unix find(1) flags that cannot execute or write (no -exec/-delete/-fprint/-ok).
_FIND_UNIX = {"-name", "-iname", "-type", "-maxdepth", "-mindepth", "-size", "-mtime", "-newer"}

# verb -> the ONLY flags (exact, lowercase) allowed after it. Verbs not listed
# here are not read-only. Used for both leading verbs and pipe filters.
VERB_PARAMS: dict[str, frozenset[str]] = {k: frozenset(v) for k, v in {
    # cmd.exe
    "dir": _DIR_CMD | _GCI, "type": set(), "findstr": _FINDSTR, "find": {"/v", "/c", "/n", "/i"} | _FIND_UNIX,
    "where": {"/r", "/q"}, "whoami": {"/all", "/groups", "/priv", "/user"}, "hostname": set(),
    "tasklist": {"/v", "/svc", "/m", "/fi", "/fo", "/nh"}, "systeminfo": {"/fo", "/nh"},
    "ver": set(), "tree": {"/f", "/a"}, "set": set(), "echo": set(),
    # PowerShell cmdlets (full names only; aliases get their cmdlet's list)
    "get-childitem": _GCI, "gci": _GCI, "ls": _GCI | {"-l", "-a", "-la", "-r", "-h", "-1"},
    "get-content": _GC, "gc": _GC, "cat": _GC | {"-n"},
    "select-string": _SELSTR, "sls": _SELSTR,
    "get-process": {"-name", "-id"}, "get-date": {"-format", "-uformat"}, "get-location": set(),
    "test-path": _PATH_PARAMS | {"-pathtype", "-isvalid"}, "get-item": _PATH_PARAMS | {"-force"},
    "get-filehash": _PATH_PARAMS | {"-algorithm"}, "get-computerinfo": set(),
    "get-command": {"-name"}, "get-volume": set(), "get-disk": set(),
    "resolve-path": _PATH_PARAMS, "get-itemproperty": _PATH_PARAMS | {"-name"},
    "get-service": {"-name"},
    # filters (only valid after a pipe)
    "more": set(), "sort": {"/r", "-r", "-n", "-u"}, "sort-object": _SORT_OBJ,
    "head": {"-n"}, "tail": {"-n"}, "select-object": _SELECT_OBJ, "select": _SELECT_OBJ,
    "measure-object": _MEASURE, "measure": _MEASURE, "out-string": set(),
    "format-table": _FMT, "ft": _FMT, "format-list": _FMT, "fl": _FMT,
    "unique": set(), "uniq": set(), "wc": {"-l", "-w", "-c"},
}.items()}
_LEADING_VERBS = frozenset({
    "dir", "type", "findstr", "find", "where", "whoami", "hostname", "tasklist", "systeminfo",
    "ver", "tree", "set", "echo", "get-childitem", "gci", "ls", "get-content", "gc", "cat",
    "select-string", "sls", "get-process", "get-date", "get-location", "test-path", "get-item",
    "get-filehash", "get-computerinfo", "get-command", "get-volume", "get-disk",
    "resolve-path", "get-itemproperty", "get-service",
})
_FILTER_VERBS = frozenset({
    "findstr", "find", "select-string", "sls", "more", "sort", "sort-object", "head", "tail",
    "select-object", "select", "measure-object", "measure", "out-string", "format-table", "ft",
    "format-list", "fl", "unique", "uniq", "wc",
})

# Words that must never appear as a bare argument: network, exec, delete/move/copy.
_BANNED_WORDS: frozenset[str] = frozenset({
    "curl", "wget", "invoke-webrequest", "iwr", "irm", "invoke-restmethod", "certutil",
    "bitsadmin", "ssh", "scp", "sftp", "ftp", "nc", "ncat", "netcat", "telnet", "tftp",
    "iex", "invoke-expression", "invoke-command", "icm", "start-process", "start", "saps",
    "powershell", "pwsh", "cmd", "wscript", "cscript", "mshta", "rundll32", "regsvr32",
    "del", "erase", "rm", "rmdir", "rd", "remove-item", "ri", "move", "mv", "move-item",
    "copy", "cp", "copy-item", "xcopy", "robocopy", "ren", "rename", "rename-item", "format",
    "set-content", "add-content", "out-file", "new-item", "ni", "mkdir", "md", "attrib",
    "taskkill", "stop-process", "kill", "reg", "net", "sc", "schtasks", "wmic", "msiexec",
    "call", "eval", "exec", "xargs", "tee",
})

_VERB_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]{0,40}$")
_URL_RE = re.compile(r"[a-z][a-z0-9+.-]*:(//|\\\\)", re.IGNORECASE)
_QUOTES = '"'  # cmd.exe: only double quotes quote
_PATTERN_VERBS = frozenset({"findstr", "find", "select-string", "sls"})
_SPACE_FLAG = re.compile(r"\s[-/]")


def _balanced_quotes(text: str) -> bool:
    return text.count('"') % 2 == 0


def _tokens(segment: str) -> list[str] | None:
    """Whitespace-split honouring "double" and 'single' quotes (quote chars kept)."""
    out: list[str] = []
    cur: list[str] = []
    quote = ""
    for ch in segment:
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = ""
        elif ch in _QUOTES:
            quote = ch
            cur.append(ch)
        elif ch == " ":
            if cur:
                out.append("".join(cur))
                cur = []
        else:
            cur.append(ch)
    if quote:
        return None
    if cur:
        out.append("".join(cur))
    return out


_RESERVED_DEVICE = re.compile(
    r"^(?:con|prn|aux|nul|clock\$|conin\$|conout\$|com[0-9¹²³]|lpt[0-9¹²³])$",
    re.IGNORECASE)


def _device_name(value: str) -> bool:
    """A Windows reserved device name (CON, NUL, COM1, con.txt ...) as any path component: opening
    it can block forever on a console / serial port (DoS) instead of reading a file."""
    for comp in re.split(r"[\\/]+", value):
        stem = re.split(r"[.:]", comp.strip(), maxsplit=1)[0].rstrip()
        if stem and _RESERVED_DEVICE.match(stem):
            return True
    return False


def _bad_path(value: str) -> bool:
    """UNC / device / extended / URL path, with '/' and '\\' treated alike."""
    if _device_name(value):
        return True
    norm = value.replace("/", "\\")
    if norm.startswith("\\\\") or "\\\\" in norm:
        return True  # \\host, \\?\, \\.\, //host, \/host, /\host, a\\b
    return bool(_URL_RE.search(value)) or "://" in value


def _arg_ok(tok: str, verb: str) -> bool:
    allowed = VERB_PARAMS[verb]
    has_quote = any(c in _QUOTES for c in tok)
    if has_quote:
        # findstr /c:"literal text" is the one flag-with-quoted-value form we accept.
        if verb in ("findstr",) and tok.lower().startswith("/c:"):
            val = tok[3:]
            if _SPACE_FLAG.search(val):
                return False
            if len(val) >= 2 and val[0] == val[-1] and val[0] in _QUOTES:
                val = val[1:-1]
            return (not any(c in _QUOTES for c in val) and not _bad_path(val)
                    and val.strip().lower() not in _BANNED_WORDS)
        # Otherwise quotes may only wrap the whole token, around a non-flag value.
        if len(tok) < 2 or tok[0] != tok[-1] or tok[0] not in _QUOTES:
            return False
        inner = tok[1:-1]
        if any(c in _QUOTES for c in inner) or inner.lstrip().startswith(("-", "/")):
            return False
        if any(c.isspace() for c in inner):
            # Whitespace inside quotes hides flag-like words from the tokenizer. Only a
            # findstr/find/Select-String search PATTERN may contain it, and never
            # whitespace followed by - or /.
            if verb not in _PATTERN_VERBS or _SPACE_FLAG.search(inner):
                return False
        return bool(inner.strip()) and not _bad_path(inner) and inner.strip().lower() not in _BANNED_WORDS
    if tok.startswith(("-", "/")):
        return tok.lower() in allowed  # EXACT parameter names only; no prefixes/aliases
    return not _bad_path(tok) and tok.lower() not in _BANNED_WORDS


def _segment_ok(segment: str, *, first: bool) -> bool:
    toks = _tokens(segment.strip())
    if not toks:
        return False
    verb_raw = toks[0]
    if not _VERB_RE.match(verb_raw):
        return False  # quotes, dots, slashes, paths, .exe etc. in the verb
    verb = verb_raw.lower()
    if verb not in (_LEADING_VERBS if first else _FILTER_VERBS) or verb in _BANNED_WORDS:
        return False
    args = toks[1:]
    if first and verb == "set" and args:
        return False  # `set X=1` assigns; bare `set` only lists
    return all(_arg_ok(a, verb) for a in args)


def is_read_only(command: object, cwd: object = None) -> bool:
    """True only for a single simple read-only command (see module docstring). ``cwd``: where relative paths resolve."""
    try:
        if not isinstance(command, str):
            return False
        cmd = command.strip()
        if not cmd or len(cmd) > MAX_LEN:
            return False
        if any(ord(c) < 32 or ord(c) > 126 for c in cmd):
            return False  # control chars, non-ASCII (unicode lookalikes, NBSP, en-dash...)
        if any(c in _FORBIDDEN_CHARS for c in cmd):
            return False
        if not _balanced_quotes(cmd):
            return False
        if store_guard.blocks_read_only(cmd, cwd):
            return False  # the attachment store (id / conversation-key shape, or a wildcard that could reach it): TL-02 M1
        if secret_reason(cmd) is not None or _opaque_in_read_context(cmd, always=True):
            return False  # reading a secret (or the environment) is not harmless: its output reaches the model
        parts = cmd.split("|")  # a `|` inside quotes is treated as a pipe too (conservative)
        if any(not p.strip() for p in parts):
            return False  # "dir |", "||"
        if not _segment_ok(parts[0], first=True):
            return False
        return all(_segment_ok(p, first=False) for p in parts[1:])
    except Exception:  # a classifier bug must fail closed
        return False


# --------------------------------------------------------------------------- secret locations
#
# A command that merely PRINTS a secret is not harmless: the output goes to the model and the UI.
# ``secret_reason`` flags (conservatively: a false positive only means "ask") any command that
# touches a known secret location or dumps the environment. It looks at the whole string after
# undoing the cheap obfuscations (quotes, ^ and ` escapes, / vs \, doubled separators, unicode
# lookalikes), so `ty^pe hub\".e"nv`, `gc ./.env`, `cat ~/.ssh/*` and `type %USERPROFILE%\.ssh\id_rsa`
# are all caught, whatever verb carries them.

# a loopback host on one of the hub's own ports (7865 prod, 7866 staging, or HUB_PORT)
_HUB_LOOPBACK = re.compile(r"(?:localhost|127(?:\.\d{1,3}){3}|\[?::1\]?|0\.0\.0\.0|\[?::\]?)\]?:(?:7865|7866)(?!\d)", re.IGNORECASE)
def _hub_port_hit(norm: str) -> bool:
    port = os.environ.get("HUB_PORT", "").strip()
    if not port.isdigit() or port in ("7865", "7866"):
        return False
    return bool(re.search(r"(?:localhost|127(?:\.\d{1,3}){3}|\[?::1\]?|0\.0\.0\.0)\]?:" + port + r"(?!\d)", norm, re.IGNORECASE))


_SECRET_NAME = r"(?:token|secret|pass(?:word|wd)?|pwd|api[_-]?key|apikey|auth|cred(?:ential)?s?|private)"
_SECRET_VAR = re.compile(r"(?:%|\$env:|\$\{env:|\$\{)[a-z0-9_.-]*" + _SECRET_NAME, re.IGNORECASE)
# basenames / path components that hold secrets (compared on the normalised string).
_SECRET_COMPONENTS = frozenset({
    "local_owner.key", "local_owner_link.txt", "hub_signing.key", "hub_signing.pub", "oauth_secret", "oauth_secret.json", "iris.db", "iris.db-wal", "iris.db-shm", "iris.sqlite",
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "known_hosts", "authorized_keys",
    ".ssh", ".aws", ".azure", ".gcloud", ".gnupg", ".kube", ".npmrc", ".netrc", "_netrc", ".pgpass", ".pypirc",
    ".git-credentials", ".gitconfig", ".docker", ".config", "config.json", "hub_token", "hub-token",
    "credentials", "credentials.json", "credentials.db", "secrets", "secrets.json", "secret.json",
    "service-account.json", "client_secret.json", "token.json", "tokens.json", "login data", "cookies",
    "web data", "local state", "logins.json", "key4.db", "cert9.db", "ntds.dit", "sam", "security",
    "user data", "profiles", "protect", "vault", "vaults", "keychain",
})
_SECRET_COMPONENTS = _SECRET_COMPONENTS | frozenset({
    ".claude.json", ".credentials.json", "gh", ".cargo", ".terraform.d", ".vscode", ".gitconfig",
    ".aws", ".config", ".m2", ".gradle", ".kube", ".docker", "hosts.yml", "hosts.yaml", "settings.xml",
    "profiles.ini", "cookies.sqlite", "places.sqlite", "formhistory.sqlite", "network", "sessions",
    "history", "login data for account", "web data for account", "extension cookies", "leveldb",
    "local storage", "indexeddb", "globalstorage", "storage.json", ".git-credential", ".config.json",
})
# any path component that NAMES a credential-ish thing (e.g. ``.credentials.json``, ``hosts.yml``,
# ``state.vscdb``, ``credentials.tfrc.json``); deliberately broader than _SECRET_NAME (no ``auth``)
_SECRET_COMP_RE = re.compile(r"cred|token|secret|passw|passwd|apikey|api[_-]key|private|hosts\.ya?ml|\.vscdb|\.tfrc"
                             r"|\.sqlite|\.pgpass|\.netrc", re.IGNORECASE)
# path fragments (compared after \-normalisation) that are secret even though each part looks innocent
_SECRET_PATH_TAILS = ("\\.git\\config", "\\.git\\credentials", "\\gh\\hosts.yml", "\\.docker\\config.json",
                      "\\.cargo\\", "\\.terraform.d\\", "\\.aws\\", "\\.ssh\\")
_SECRET_SUFFIXES = (".env", ".pem", ".key", ".pfx", ".p12", ".ppk", ".kdbx", ".keystore", ".jks", ".asc")
_SECRET_PREFIXES = (".env", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "oauth_secret", "iris.db")
_SECRET_FRAGMENTS = (
    "\\google\\chrome", "\\microsoft\\edge", "\\bravesoftware", "\\mozilla\\firefox", "\\opera software",
    "\\microsoft\\credentials", "\\microsoft\\protect", "\\microsoft\\vault", "\\system32\\config",
    "\\windows\\repair", "credential manager", "\\.ssh", "~\\.ssh", "\\.aws\\", "\\.gnupg",
)
_ENV_VERBS = frozenset({
    "env", "printenv", "export", "get-variable", "gv", "cmdkey", "vaultcmd", "reg", "regedit", "reg.exe",
    "klist", "mimikatz", "procdump", "gpg", "ssh-add", "keytool", "secedit", "wmic",
})
_PS_PROVIDERS = ("env:", "variable:", "hkcu:", "hklm:", "hkcr:", "hku:", "hkcc:", "cert:", "wsman:")
_WILD_TARGETS = (".env", "local_owner.key", "hub_signing.key", "oauth_secret", "iris.db", "id_rsa", "id_ed25519", "id_ecdsa", "config.json",
                 "credentials", "token.json", "secrets.json", ".npmrc", ".netrc")
_ZERO_WIDTH = dict.fromkeys(map(ord, "​‌‍⁠﻿­‪‫‬‭‮⁦⁧⁨⁩"), None)
_SEG_SPLIT = re.compile(r"[|&;\n\r(){}]+")
_PREFIX_WORDS = frozenset({"cmd", "cmd.exe", "/c", "/k", "\\c", "\\k", "call", "start", "powershell", "powershell.exe", "pwsh",
                           "-command", "-c", "-noprofile", "-nologo", "-noninteractive", "-executionpolicy",
                           "bypass", "&", "&&", "iex", "invoke-expression", "if", "else", "do", "echo.", "time"})


def _normalise(command: str) -> str:
    import unicodedata
    text = unicodedata.normalize("NFKC", command).translate(_ZERO_WIDTH).lower()
    text = re.sub(r"[\"'`^]", "", text)                     # quote / caret / backtick escapes
    text = text.replace("/", "\\")
    text = re.sub(r"\\{2,}", "\\\\", text)                  # doubled separators (but see UNC: irrelevant here)
    return text


# ---- parser-differential defences -------------------------------------------------------------
# cmd, PowerShell, findstr and the C runtime each parse a command line differently, so a name we
# cannot read as a plain literal path (concatenation, variables, odd quoting, 8.3 / ADS / device
# prefixes) is NOT trusted in a "reading" context: it fails closed and asks.

_READ_CONTEXT = re.compile(
    r"\b(?:type|cat|gc|get-content|more|select-string|sls|findstr|find|import-csv|import-clixml|convertfrom-json|"
    r"sort|fc|comp|print|expand|for|clip|robocopy|xcopy|certutil|bitsadmin|curl|wget|iwr|irm|invoke-webrequest|invoke-restmethod|"
    r"get-item|gi|get-itemproperty|copy|cp|xcopy|robocopy|move|mv|powershell|pwsh|cmd|iex|invoke-expression|"
    r"start|certutil|readalltext|readallbytes|readalllines|readlines|openread|streamreader)\b|\[(?:system\.)?io\.|\bopen\s*\(",
    re.IGNORECASE)
_DYNAMIC = re.compile(
    r"\$|\+|-join\b|\s-f\s|`|\^|%|\bforeach\b|\bforeach-object\b|\bfor\s+/f\b|\bset\s+/a\b|!\w+!|\[[^\]\s]+\]::")
_MID_QUOTE = re.compile(r"[A-Za-z0-9_.\\/~-][\"']|[\"'][A-Za-z0-9_.\\/~]")
_ADS = re.compile(r"[A-Za-z0-9_.]:[A-Za-z$_]")
_DEVICE_PREFIX = re.compile(r"\\\\[?.]\\|^//[?.]/|\\\\localhost\\|\\\\127\.0\.0\.1\\|\\\\\w[\w.-]*\\[a-z]\$", re.IGNORECASE)
_SAFE_VARS = frozenset({"temp", "tmp", "userprofile", "homepath", "cd", "username", "computername", "systemroot",
                        "windir", "os", "date", "time", "random", "errorlevel", "userdomain"})
_VAR_USE = re.compile(r"%([A-Za-z0-9_]+)%")
_SECRET_ROOT_FILES = ("hub/.env", "hub/oauth_secret", "hub/oauth_secret.json", "hub/iris.db", "hub/iris.db-wal",
                      "hub/iris.db-shm", "voice/config.json", "clients/laptop/config.json",
                      "clients/hub-dashboard/config.json")


def _repo_root():
    from pathlib import Path
    return Path(__file__).resolve().parents[2]


_NONLOCAL = re.compile(r"^\\\\|^//|\\\\[?.]\\|//[?.]/|@ssl|@\d+|^[a-z][a-z0-9+.-]+://|\\\\\w", re.IGNORECASE)
_TOKEN_SPLIT = re.compile(r"[\s<>|&,;=()]+")
_FILE_VERBS = re.compile(r"\b(?:type|cat|gc|get-content|more|select-string|sls|findstr|sort|fc|comp|print|expand|clip|import-csv)\b", re.IGNORECASE)
_IO_TIMEOUT_S = 2.0
_SWITCH = re.compile(r"^[/-][A-Za-z?]+(?::[^\\/]*)?$")
_GLOB_CAP = 200


def _is_local_path(tok: str) -> bool:
    r"""True only for a relative path or one on a fixed LOCAL drive. UNC, device (\\?\ \\.\), WebDAV
    (@SSL / @port), URL and network/removable-drive paths are never local (and never touched)."""
    import os
    t = tok.replace("/", "\\")
    if _NONLOCAL.search(t) or _NONLOCAL.search(tok):
        return False
    m = re.match(r"^([A-Za-z]):", t)
    if not m:
        return ":" not in t
    if os.name != "nt":
        return False
    try:
        import ctypes
        return ctypes.windll.kernel32.GetDriveTypeW(m.group(1).upper() + ":\\") == 3  # DRIVE_FIXED
    except Exception:  # noqa: BLE001 - cannot tell: not local
        return False


def _guarded(fn, *args):
    """Run a filesystem call with a hard time limit. (result, timed_out_or_failed)."""
    import concurrent.futures as cf
    pool = cf.ThreadPoolExecutor(max_workers=1)
    try:
        return pool.submit(fn, *args).result(timeout=_IO_TIMEOUT_S), False
    except Exception:  # noqa: BLE001 - timeout or OS error: caller fails closed
        return None, True
    finally:
        pool.shutdown(wait=False)


def _secret_component(comp: str) -> bool:
    # Windows ignores trailing dots and spaces (``config.json.`` IS ``config.json``); a host whose own path
    # functions do not (Linux CI) must classify the same text the same way, so strip them here.
    comp = comp.strip().rstrip(". ").lower() if comp.strip(". ") else ""
    return bool(comp) and (comp in _SECRET_COMPONENTS or comp.endswith(_SECRET_SUFFIXES)
                           or comp.startswith(_SECRET_PREFIXES) or bool(_SECRET_COMP_RE.search(comp)))


def _looks_secret_path(real: str, secrets: list[str]) -> bool:
    if real in secrets:
        return True
    real = re.sub(r"[. ]+(?=[\\/]|$)", "", real)      # trailing dots/spaces on a component are ignored by Windows
    if real in secrets:
        return True
    low = "\\" + re.sub(r"[\\/]+", "\\\\", real.lower()) + "\\"
    if any(t in low for t in _SECRET_PATH_TAILS):
        return True
    return any(_secret_component(p) for p in re.split(r"[\\/]+", real) if p)


_PLAIN_GET_VERBS = frozenset({"curl", "iwr", "irm", "invoke-webrequest", "invoke-restmethod"})
_PLAIN_GET_FLAGS = frozenset({"-s", "-ss", "-l", "-sl", "-i", "--silent", "--location", "-usebasicparsing"})
_PLAIN_URL = re.compile(r"^https://[A-Za-z0-9.-]+(:\d+)?(/[^\s]*)?$")


def _plain_https_get(command: str) -> bool:
    """True only for ``curl|iwr|irm [harmless flags] https://host/path`` as the WHOLE command: leading verb,
    exactly one https URL, no chaining/pipes/redirects/expansions, no output, upload, method or header flags."""
    cmd = command.strip()
    if not cmd or any(c in cmd for c in "|&;<>`$^%(){}!@'\"\r\n\t"):
        return False
    toks = [t for t in cmd.split(" ") if t]
    if not toks or toks[0].lower() not in _PLAIN_GET_VERBS:
        return False
    urls = 0
    for t in toks[1:]:
        if _PLAIN_URL.match(t):
            urls += 1
        elif t.lower() not in _PLAIN_GET_FLAGS:
            return False
    return urls == 1


def _path_problem(tokens: list[str], command: str = "") -> str | None:
    """Reason if any argument is a non-local path, or (after link resolution / wildcard expansion, local
    paths only) lands on a secret file. NEVER does filesystem I/O for a non-local path."""
    import glob
    import os
    root = _repo_root()
    secrets = [os.path.normcase(os.path.abspath(str(root / rel))) for rel in _SECRET_ROOT_FILES]
    plain_get = _plain_https_get(command)
    for tok in tokens:
        if not tok or _SWITCH.match(tok):
            continue                                   # a /s, -Recurse, /a:d, /c:text switch, not a path
        if plain_get and re.match(r"^https://\S+$", tok, re.IGNORECASE):
            continue                                   # the ONE allowed URL use: a plain https GET (see _plain_https_get)
        if not _is_local_path(tok):
            return "uses a network, device or non-local path"
        if any(m.group(1).lower() not in _SAFE_VARS for m in _VAR_USE.finditer(tok)):
            return "expands an environment variable the check cannot resolve"
        t = _VAR_USE.sub(lambda m: os.environ.get(m.group(1), ""), tok)
        if not _is_local_path(t):
            return "uses a network, device or non-local path"
        cands = [t, str(root / t)]
        if any(c in t for c in "*?["):                 # expand against cwd + repo root and test EVERY match
            matches: list[str] = []
            for pat in cands:
                if not _is_local_path(pat):
                    return "uses a network, device or non-local path"
                found, bad = _guarded(glob.glob, pat)
                if bad:
                    return "a wildcard that could not be expanded safely"
                matches += found or []
            if len(matches) > _GLOB_CAP:
                return "a wildcard that matches too many files to check"
            cands = matches
        for cand in cands:
            norm = os.path.normcase(os.path.abspath(cand))       # no I/O
            if _looks_secret_path(norm, secrets):
                return "touches a file or folder that holds secrets"
            real, bad = _guarded(os.path.realpath, cand)          # follows links / junctions (local only)
            if bad:
                return "a path whose links could not be resolved safely"
            if _looks_secret_path(os.path.normcase(real), secrets):
                return "resolves (through a link or relative hop) to a file that holds secrets"
    return None


def _mid_token_quote(command: str) -> bool:
    """A quote that opens in the middle of a word (``.e""nv``, ``a"b"``) or is followed by more word
    characters after it closes: the pieces are glued into one name by the shell. ``/c:"x"`` and
    ``name="x"`` (quote right after ``:`` or ``=``) are ordinary."""
    quote = ""
    prev = " "
    for i, ch in enumerate(command):
        if quote:
            if ch == quote:
                nxt = command[i + 1] if i + 1 < len(command) else " "
                if prev == quote or not (nxt.isspace() or nxt in ")|,;"):
                    return True       # empty "" pair inside a word, or text glued after the closing quote
                quote = ""
        elif ch in "\"'":
            if not (prev.isspace() or prev in "(:=,;|"):
                return True
            quote = ch
        prev = ch
    return False


def _opaque_in_read_context(command: str, always: bool = False) -> str | None:
    raw = command.replace("/", "\\")
    if not always and not _READ_CONTEXT.search(command):
        return None
    if _DEVICE_PREFIX.search(raw):
        return "uses a UNC / device path prefix"
    for m in _VAR_USE.finditer(command):
        if m.group(1).lower() not in _SAFE_VARS:
            return "expands an environment variable in a file-reading command"
    stripped = _VAR_USE.sub("", command)
    if _DYNAMIC.search(stripped.replace("%", "")):
        return "builds a path or command dynamically (concatenation / variables / escapes)"
    if _mid_token_quote(command):
        return "splits a name with quotes"
    no_switches = re.sub(r"(?<!\S)[/-][A-Za-z?]+:\S*", "", command)      # /a:d /o:n /c:text are switches
    if _ADS.search(re.sub(r"\b[a-z]:\\", "", no_switches, flags=re.IGNORECASE)):
        return "uses an alternate data stream name"
    if re.search(r"~\d", command):
        return "uses a short (8.3) file name"
    return None


def secret_reason(command: object) -> str | None:
    """Why ``command`` touches a secret location or dumps the environment, or None.

    Conservative on purpose; used both to refuse the read-only fast path and to force a
    confirmation (see ``hub.agent.risk``)."""
    try:
        if not isinstance(command, str) or not command.strip():
            return None
        if len(command) > MAX_SECRET_SCAN:
            # The analysis below is super-linear; refuse to run it on a huge hostile string (ReDoS / CPU
            # exhaustion). Fail closed: "cannot analyse" means the command is confirmed, never auto-run.
            return "is too long to analyse safely"
        norm = _normalise(command)
        if _HUB_LOOPBACK.search(norm) or _hub_port_hit(norm) or net_guard.text_targets_hub(command):
            return "calls IRIS's own hub API on loopback (tools may not reach the hub's local-owner endpoints)"
        if _SECRET_VAR.search(norm):
            return "prints a secret-looking environment variable"
        if re.search(r"%[^%\s]*:~[^%]*%", norm) or re.search(r"%[^%\s]+:[^%=\s]+=[^%]*%", norm):
            return "uses environment-variable string tricks"
        if re.search(r"\[environment\]::|\$env:|\$\{env|\bgetenv\b|os\.environ|\benviron\b", norm):
            return "reads environment variables"
        if re.search(r"(?:^|[\s\\])-(?:enc|ec|encodedcommand|e)\s", norm) and "powershell" in norm:
            return "runs an encoded PowerShell command"
        _padded = "\\" + norm.replace("/", "\\") + "\\"
        if any(t in _padded for t in _SECRET_PATH_TAILS):
            return "touches a file or folder that holds secrets"
        for frag in _SECRET_FRAGMENTS:
            if frag in norm:
                return "touches a credential store or browser profile"
        tokens = [t for t in re.split(r"[\s,=:;|&<>()]+", norm) if t]
        for tok in re.split(r"\s+", norm):
            low = tok.strip(",;|&<>()")
            if any(low.startswith(p) for p in _PS_PROVIDERS):
                return "reads the environment, registry or a credential provider"
        for tok in tokens:
            for comp in re.split(r"[\\]+", tok):
                comp = comp.strip()
                if not comp:
                    continue
                if _secret_component(comp):
                    return "touches a file or folder that holds secrets"
                if "~" in comp and re.search(r"~\d", comp):
                    return "uses a short (8.3) file name"
                if any(c in comp for c in "*?[") and any(fnmatch.fnmatchcase(w, comp) for w in _WILD_TARGETS):
                    return "a wildcard that can match a secrets file"
        opaque = _opaque_in_read_context(command)
        if opaque:
            return f"{opaque}; the target cannot be verified"
        problem = _path_problem([t.strip("\"'") for t in _TOKEN_SPLIT.split(command) if t.strip("\"'")], command)
        if problem:
            return problem
        for seg in _SEG_SPLIT.split(norm):
            words = seg.split()
            while words and words[0] in _PREFIX_WORDS:
                words = words[1:]
            if not words:
                continue
            verb = words[0]
            if verb in _ENV_VERBS:
                return "dumps the environment, registry or credential store"
            if verb == "set":          # `set`, `set X`, `set IRIS` list variables; `set X=1` mutates
                return "lists or sets environment variables"
        return None
    except Exception:  # noqa: BLE001 - a classifier bug must fail closed (treat as touching secrets)
        return "could not be analysed safely"
