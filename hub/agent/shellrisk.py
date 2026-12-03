"""Which shell commands are risky whatever the model calls them (owner policy: "confirm risky actions only").

``reason(command)`` returns why a command needs the owner's yes, or None. It covers deleting files and folders,
discarding work (git), shut down / restart / log off / hibernate, stopping programs and services, disks, registry keys,
scheduled tasks and accounts, installing and uninstalling software, download-then-run, and wrappers it cannot read
(encoded, built at run time, code piped into a shell). ``hub.agent.risk`` calls it after its other heuristics, so it
can only turn "no approval needed" into "ask", never the other way round. Strings are only classified, never run.

How it reads a command: split into statements the way the shell would (quotes, carets, chaining, pipes, brackets),
then judge the COMMAND WORD of each statement, so ``git commit -m "remove shutdown"`` and ``findstr reboot log.txt``
stay free. Wrappers (``cmd /c``, ``powershell -c``, ``bash -c``, ``wsl``, ``ssh``, ``sudo``, ``start`` ...) are opened
and their contents judged the same way. The top level is read as cmd.exe (the hub's shell) plus the PowerShell and
Unix command names, because a command may be sent to another device. Both the raw text and its Unicode-normalised
form are read. Where the hub's own cmd.exe runs it, ``; ( )`` after ``echo`` are text.

``git checkout <one word>`` also looks whether that path exists on this machine (never on a network path).

Not a sandbox. A script file or a program run by name can do anything (running project scripts and builds is meant to
stay free), and so can code handed to an interpreter in a form the few patterns here do not recognise.
"""
from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import dataclass, field

MAX_LEN = 8000          # the approval-card capacity: longer text is not analysed, it asks
MAX_DEPTH = 6
MAX_STEPS = 600         # statements and sub-commands looked at before giving up (asking)

DELETE = "deletes files or data"
DISCARD = "discards work in a git repository"
POWER = "shuts down, restarts, logs off or hibernates the machine"
STOP = "stops a running program or service"
DISK = "formats, repartitions or wipes a disk"
SYSTEM = "deletes registry keys, scheduled tasks, accounts or credentials"
INSTALL = "installs, updates or removes software or packages"
FETCH_RUN = "downloads something and then runs it"
ENCODED = "runs an encoded command that cannot be checked"
OPAQUE = "builds or hides the command it runs, so it cannot be checked"
TASK = "disables a scheduled task"
METHOD = "calls a method that deletes, stops or shuts down, or builds code to run"


def _table(why: str, names: str) -> dict[str, str]:
    return {n: why for n in names.split()}


# command words that ask whatever their arguments are (a lone /? or --help is still free)
_ALWAYS: dict[str, str] = {
    **_table(DELETE, "del erase rd rmdir rm ri unlink shred srm sdelete sdelete64 deltree truncate rimraf del-cli "
                     "clc cli clp rp"),
    **_table(POWER, "logoff reboot halt poweroff psshutdown tsshutdn pm-suspend pm-hibernate"),
    **_table(STOP, "taskkill tskill kill pkill killall spps spsv pskill fkill"),
    **_table(DISK, "format diskpart fdisk cfdisk sfdisk parted gdisk sgdisk wipefs mke2fs mkswap"),
    **_table(SYSTEM, "userdel deluser groupdel delgroup dsrm regini"),
    **_table(INSTALL, "msiexec wusa pkgmgr cinst cuninst cup easy_install"),
    **_table(OPAQUE, "iex invoke-expression mshta rundll32 regsvr32 invoke-cimmethod invoke-wmimethod"),
}

# PowerShell Verb-Noun: these verbs ask, apart from the harmless nouns below
_CMDLET_VERBS = {"remove": DELETE, "clear": DELETE, "uninstall": INSTALL, "install": INSTALL, "stop": STOP,
                 "restart": STOP, "unregister": SYSTEM, "format": DISK, "initialize": DISK}
_PROGRAM_NOUNS = frozenset("check code lint test tests".split())      # format-check, install-check: program names
_DISK_NOUNS = frozenset("volume disk partition drive tpm securebootuefi".split())   # all that format-/initialize- ask for
_CMDLET_HARMLESS = frozenset(
    "remove-variable remove-module remove-job remove-event remove-typedata remove-alias remove-pssession "
    "remove-psbreakpoint clear-host clear-variable clear-error clear-dnsclientcache stop-transcript stop-job "
    "stop-trace unregister-event format-table format-list format-wide format-custom format-hex".split())
_CMDLETS: dict[str, str] = {
    **_table(TASK, "disable-scheduledtask"),
    **_table(INSTALL, "update-module update-package update-script add-appxpackage add-apppackage add-appxprovisionedpackage "
                      "add-windowscapability add-windowspackage add-windowsfeature enable-windowsoptionalfeature "
                      "disable-windowsoptionalfeature"),
    **_table(POWER, "stop-computer restart-computer suspend-computer shutdown-computer"),
    **_table(STOP, "suspend-service"),
    **_table(DISK, "new-partition resize-partition set-partition set-disk reset-physicaldisk"),
    **_table(DELETE, "disable-computerrestore"),
}

# package managers: the subcommands that change what is installed
_PACKAGES: dict[str, frozenset[str]] = {k: frozenset(v.split()) for k, v in {
    "pip": "install uninstall",
    "pipx": "install uninstall run upgrade upgrade-all uninstall-all inject reinstall reinstall-all",
    "npm": "install i in ins inst insta instal isnt isnta isntal isntall add ci uninstall un unlink remove rm r "
           "update up upgrade udpate link ln install-test it install-ci-test cit dedupe prune create",
    "pnpm": "install i add remove rm uninstall un update up upgrade dlx link import prune create",
    "yarn": "install add remove upgrade up dlx link create upgrade-interactive",
    "bun": "install i add remove rm update x create link",
    "poetry": "install add remove update sync",
    "pipenv": "install uninstall update sync upgrade",
    "uv": "add remove sync",
    "conda": "install remove uninstall update upgrade create",
    "mamba": "install remove uninstall update upgrade create",
    "micromamba": "install remove uninstall update upgrade create",
    "cargo": "install uninstall add remove rm",
    "go": "install get",
    "gem": "install uninstall update",
    "choco": "install uninstall upgrade",
    "winget": "install uninstall add remove rm import configure",
    "scoop": "install uninstall update",
    "apt": "install remove purge upgrade dist-upgrade full-upgrade autoremove reinstall",
    "apt-get": "install remove purge upgrade dist-upgrade autoremove reinstall",
    "aptitude": "install remove purge upgrade safe-upgrade full-upgrade reinstall",
    "dnf": "install remove erase upgrade update reinstall autoremove",
    "yum": "install remove erase upgrade update reinstall autoremove",
    "zypper": "install in remove rm update up dist-upgrade dup",
    "apk": "add del upgrade",
    "brew": "install uninstall remove rm upgrade reinstall",
    "snap": "install remove refresh",
    "flatpak": "install uninstall remove update",
    "nuget": "install",
    "rustup": "install uninstall update",
}.items()}
# two-word forms: <tool> <group> <verb>
_PACKAGE_PAIRS: dict[tuple[str, str], frozenset[str]] = {k: frozenset(v.split()) for k, v in {
    ("uv", "pip"): "install uninstall sync", ("uv", "tool"): "install uninstall upgrade run",
    ("uv", "python"): "install uninstall", ("conda", "env"): "remove create update",
    ("mamba", "env"): "remove create update", ("dotnet", "tool"): "install uninstall update",
    ("dotnet", "workload"): "install uninstall update", ("rustup", "toolchain"): "install uninstall",
    ("rustup", "component"): "add remove", ("rustup", "target"): "add remove", ("poetry", "self"): "add remove update",
    ("npm", "audit"): "fix", ("pnpm", "audit"): "--fix", ("gh", "extension"): "install remove upgrade",
}.items()}
# flags whose NEXT word is their value (so it is not mistaken for the subcommand)
_VALUE_FLAGS = frozenset("--prefix --proxy --cwd --dir --directory --registry --index-url --python --log --workspace "
                         "--filter --project --manifest-path --name -n -w -C -F".split())

# opens another command: <wrapper> [options] <command ...>; value = options that take the next word
_PREFIX_WRAPPERS: dict[str, frozenset[str]] = {k: frozenset(v.split()) for k, v in {
    "sudo": "-u -g -h -p -C -r -t -U --user --group --host --prompt --chdir --role --type --close-from --other-user",
    "doas": "-u -C", "gsudo": "-u --user", "nohup": "", "env": "-u -C -S --unset --chdir --split-string",
    "nice": "-n --adjustment", "stdbuf": "-i -o -e", "time": "-o -f", "timeout": "-s -k /t --signal --kill-after",
    "xargs": "-I -n -P -d -E -L -s -a --max-args --max-procs --delimiter --max-lines --max-chars --arg-file",
    "winpty": "", "busybox": "", "command": "", "exec": "-a", "builtin": "", "setsid": "", "elevate": "", "winrs": "",
    "conhost": "--width --height --signal --server --feature",
}.items()}

_SHIMS = frozenset("npm npx yarn pnpm pip pip3 code az gcloud conda choco scoop winget bun".split())
_SHELLS = frozenset("bash sh zsh dash ash ksh fish".split())
_PYTHON = re.compile(r"^(?:python|pythonw|py|pypy)(?:\d(?:\.\d+)?)?$")
_INTERPRETERS = _SHELLS | frozenset("node cmd powershell pwsh wscript cscript mshta ruby perl php java msiexec "
                                    "rundll32 regsvr32".split())
_LAUNCHERS = frozenset("start saps start-process invoke-item ii call source . chmod iex invoke-expression".split())
_SCRIPT_EXT = (".exe", ".com", ".bat", ".cmd", ".ps1", ".msi", ".vbs", ".js", ".jar", ".sh", ".hta", ".scr", ".py")
_DATA_MODULES = frozenset("pytest json.tool unittest ruff mypy".split())
_DOWNLOADERS = frozenset("curl wget iwr irm invoke-webrequest invoke-restmethod start-bitstransfer".split())
_KEYWORDS = frozenset("else elif do then try catch finally begin process end return throw while until !".split())

# .NET / WMI method calls, looked for outside quotes only
_METHODS = re.compile(
    r"(?:\.|::)\s*(?:delete\w*|kill|terminate|win32shutdown|reboot|shutdown|stopservice|setsuspendstate|exitwindowsex|"
    r"uninstall|invokescript)\s*\(|\)\s*\.\s*\$\w+\s*\(|\$\w+\s*\.\s*\$\w+\s*\(|scriptblock\]\s*::\s*create"
    r"|process\]\s*::\s*start", re.IGNORECASE)
_FETCH_METHODS = re.compile(r"\.\s*download(?:string|file|data)\w*\s*\(", re.IGNORECASE)

# code handed to an interpreter on the command line: destructive calls, or anything that runs more code
_CODE = {
    "python": re.compile(
        r"\bos\s*\.\s*(?:remove|unlink|rmdir|removedirs|replace|truncate|kill|system|popen|exec\w*|spawn\w*|startfile)\b"
        r"|\bshutil\s*\.\s*(?:rmtree|move)\b|\.\s*(?:unlink|rmdir|kill|terminate)\s*\(|\bsend2trash\b|\bwinreg\b"
        r"|\bsubprocess\b|\bctypes\b|(?<![\w.])(?:eval|exec|__import__|getattr)\s*\(|\b(?:__builtins__|builtins)\b"
        r"|\bimportlib\b|\bb64decode\b|\bensurepip\b|\bpip\s*\.\s*main\b"),
    "node": re.compile(r"\bunlink\w*\b|\brm(?:dir)?(?:sync)?\s*\(|child_process|process\s*\.\s*kill"
                       r"|(?<![\w.])eval\s*\(|\b(?:globalthis|global|window)\s*\.\s*eval\b|\bfunction\s*\(\s*['\"]",
                       re.IGNORECASE),
    "script": re.compile(r"\bunlink\b|\brmdir\b|\bsystem\b|\bexec\b|\bkill\b|file\s*\.\s*delete|fileutils|`", re.IGNORECASE),
}

# names of ``os`` / ``shutil`` that delete, overwrite, stop or run things (and anything private or ``*``)
_RISKY_ATTR = re.compile(r"remove|unlink|rmdir|removedirs|replace|renames?|truncate|kill|killpg|system|popen|exec\w*|"
                         r"spawn\w*|startfile|rmtree|move|_\w*|\*")


def _risky_import(code: str) -> bool:
    """``from os import remove`` / ``import os as o; o.remove`` and anything about them that cannot be followed;
    ``from os import path`` or ``o.getcwd()`` are ordinary."""
    for m in re.finditer(r"\bfrom\s+(?:os|shutil)\s+import\s+(\([^)]*\)|[^;\n]+)", code):
        for item in m.group(1).strip("() \t\"'").split(","):
            words = item.split()
            if words and (not re.fullmatch(r"\w+", words[0]) or _RISKY_ATTR.fullmatch(words[0])):
                return True
    for m in re.finditer(r"\b(?:os|shutil)\s+as\s+(\w+)", code):
        uses = [use for use in re.finditer(rf"(?<![\w.]){m.group(1)}\b", code)
                if not re.search(r"\bas\s+$", code[:use.start()])]          # not the import itself
        if not uses:
            return True                           # whatever happens to it is somewhere we cannot see
        for use in uses:
            attr = re.match(r"\s*\.\s*(\w+)", code[use.end():])
            if not attr or _RISKY_ATTR.fullmatch(attr.group(1)):
                return True                       # passed around, or a risky attribute
    return False


# inline-code options: the group is code glued to the option (``-e"..."``, ``--eval=...``)
_INLINE = {
    "node": re.compile(r"^(?:--eval|--print)(?:=(.*))?$|^-(?:pe|ep|e|p)(.*)$", re.DOTALL),
    "perl": re.compile(r"^-[A-Za-z0-9]*?[eE](.*)$", re.DOTALL),
    "ruby": re.compile(r"^-[A-Za-z0-9]*?e(.*)$", re.DOTALL),
    "php": re.compile(r"^-r(.*)$", re.DOTALL),
}
# ``(gi x).'Delete'()`` is ``.Delete()``; ``@('/c','x')`` is the same argument list without the brackets
_QUOTED_METHOD = re.compile(r"(\.|::)\s*(['\"])(\w+)\2(\s*\()")
_STRINGS = r"((?:\s*(?:'[^']*'|\"[^\"]*\")\s*,?)+\s*)"
_ARRAY_LITERAL = re.compile(r"@\(" + _STRINGS + r"\)")
_ARGUMENT_ARRAY = re.compile(r"(?i)(\s-a(?:r(?:g\w*)?)?(?:\s+|:\s*))\(" + _STRINGS + r"\)")
# ``.Stop()`` is a method of many things (a stopwatch); it asks when the command is about services, processes or VMs
_STOP_CALL = re.compile(r"\.\s*stop\s*\(", re.IGNORECASE)
_STOPPABLE = re.compile(r"service|\bgsv\b|win32_|get-process|\bgps\b|get-vm\b|get-website|get-iis", re.IGNORECASE)

_ATTACHED = re.compile(r"^((?:.*[\\/])?(?:del|erase|rd|rmdir|format|shutdown|taskkill|cmd|start|call|logoff|diskpart|"
                       r"reg|sc|net)(?:\.exe|\.com)?)((?:/[A-Za-z?](?::[^/\\\s]*)?)+)$", re.IGNORECASE)
_PUNCTUATED = re.compile(r"^(del|erase|rd|rmdir|shutdown|taskkill|format|cmd|call|start|logoff)(?=[,=;+\[]|\.[\\/])",
                         re.IGNORECASE)
_DYNAMIC_NAME = re.compile(r"%[^%\s]*%|![^!\s]+!|\$|^%%?~?\w+$")
_TRANSLATE = {**dict.fromkeys(map(ord, "‒–—―−"), "-"),
              **dict.fromkeys(map(ord, "‘’‚‛"), "'"),
              **dict.fromkeys(map(ord, "“”„"), '"')}
_ESCAPE = {"cmd": "^", "ps": "`", "sh": "\\"}


@dataclass
class _Word:
    raw: str      # after this shell's escapes, quotes kept (what a child shell would receive)
    val: str      # the same with quotes removed


@dataclass
class _Statement:
    words: list[_Word] = field(default_factory=list)
    piped: bool = False     # reads the previous command's output
    call: bool = False      # started with the call operator (& or .)


@dataclass
class _Parsed:
    statements: list[_Statement]
    bare: str               # the text outside quotes
    nested: list[str]       # $( ... ) found inside double quotes
    balanced: bool
    dynamic_call: bool      # & ( ... ): the command is the result of an expression


def _parse(text: str, dialect: str, literal_echo: bool = True, double_quotes: bool = True) -> _Parsed:
    text = re.sub(re.escape(_ESCAPE[dialect]) + r"\r?\n", "", text)         # line continuation
    esc = _ESCAPE[dialect]
    statements: list[_Statement] = []
    current = _Statement()
    raw: list[str] = []
    val: list[str] = []
    bare: list[str] = []
    quoted: list[str] = []
    nested: list[str] = []
    quote = ""
    soft = False            # cmd only: '...' is not a quote there, but it does protect ; ( ) { } (PowerShell / sh text)
    has_token = False
    skip_target = False
    dynamic_call = False
    depth = 0               # cmd: brackets that opened a block
    soft_depth = 0          # brackets opened inside the soft quote

    def echoing() -> bool:
        first = current.words[0].val if current.words else "".join(val)
        return first.lstrip(",;=@").lower() == "echo"

    def end_word() -> None:
        nonlocal has_token, skip_target, soft
        if has_token:
            if skip_target:
                skip_target = False
            else:
                current.words.append(_Word("".join(raw), "".join(val)))
        raw.clear()
        val.clear()
        has_token = False

    def end_statement(piped: bool = False) -> None:
        nonlocal current, skip_target
        end_word()
        skip_target = False
        if current.words:
            statements.append(current)
            current = _Statement(piped=piped)
        else:
            current.piped = current.piped or piped

    def put(r: str, v: str) -> None:
        nonlocal has_token
        raw.append(r)
        val.append(v)
        has_token = True

    i, n = 0, len(text)
    while i < n:
        c = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if quote:
            if c == quote:
                if quote == '"':
                    nested.extend(_substitutions("".join(quoted)))
                    if dialect == "sh":
                        nested.extend(re.findall(r"`([^`]*)`", "".join(quoted)))
                quote = ""
                put(c, "")
                bare.append(c)
            elif quote == '"' and ((dialect == "ps" and c == "`" and nxt) or
                                   (dialect == "sh" and c == "\\" and nxt and nxt in '"\\$`')):
                put(nxt, nxt)
                quoted.append(nxt)
                i += 1
            else:
                put(c, c)
                quoted.append(c)
            i += 1
            continue
        if c == "^" and dialect == "cmd" and nxt.isspace():
            i += 1                       # read ``del^ x`` as two words
            continue
        if c == esc and nxt:
            put(nxt, nxt)
            bare.append(nxt)
            i += 2
            continue
        if (c == '"' and double_quotes) or (c == "'" and dialect != "cmd"):
            quote = c
            quoted.clear()
            put(c, "")
            bare.append(c)
            i += 1
            continue
        if c == "'":
            if soft:
                soft = False
            elif not has_token and text.find("'", i + 1) >= 0:
                soft, soft_depth = True, 0
            put(c, c)
            i += 1
            continue
        if not soft:
            bare.append(c)
        if c in " \t\f\v":
            end_word()
        elif c in "\r\n":
            soft = False
            end_statement()
        elif c in "<>" or (c == "&" and nxt == ">" and dialect == "sh"):      # cmd reads ``x&>>log y`` as x & y
            if c == "<":
                current.piped = True     # input from a file feeds a shell exactly like a pipe
            if has_token and re.fullmatch(r"\d|\*", "".join(val)):
                raw.clear()
                val.clear()
                has_token = False
            end_word()
            i += 1
            while i < n and text[i] in "<>":
                i += 1
            if i < n and text[i] == "&":
                i += 1
                while i < n and (text[i].isdigit() or text[i] == "-"):
                    i += 1
            else:
                skip_target = True
            continue
        elif c == "&":
            soft = False
            if nxt == "&":
                end_statement()
                i += 1
            elif not current.words and not has_token:
                current.call = True
            else:
                end_statement()
        elif c == "|":
            soft = False
            if nxt == "|":
                end_statement()
                i += 1
            else:
                end_statement(piped=True)
        elif c == "#" and dialect != "cmd" and not has_token:
            while i < n and text[i] not in "\r\n":
                i += 1
            continue
        elif soft and not (c in ")}" and soft_depth == 0):    # a bracket opened OUTSIDE the quote still closes
            soft_depth += {"(": 1, "{": 1, ")": -1, "}": -1}.get(c, 0)
            put(c, c)
        elif (dialect == "cmd" and literal_echo and c in ";(){}" and depth == 0 and echoing()
              and not (c == "(" and val and val[-1] == "$")):
            put(c, c)                                  # cmd prints the rest of an echo line
        elif c == "{" and val and val[-1].endswith("@") and (m := re.compile(r"\{[\w\-:. ]*\}").match(text, i)):
            put(m.group(0), m.group(0))               # git revision syntax: stash@{0}, HEAD@{1}
            i = m.end()
            continue
        elif c in ";(){}" or (c == "`" and dialect != "ps"):
            if c == "(":
                end_word()
                words = [w.val for w in current.words]
                if (current.call and not words) or words in (["."], ["&"]):
                    dynamic_call = True
            if c in "()":
                depth = max(0, depth + (1 if c == "(" else -1))
            soft = False
            end_statement()
        else:
            put(c, c)
        i += 1
    balanced = not quote
    end_statement()
    return _Parsed(statements, "".join(bare), nested, balanced, dynamic_call)


def _substitutions(text: str) -> list[str]:
    out: list[str] = []
    start = text.find("$(")
    while start >= 0:
        depth, j = 1, start + 2
        while j < len(text) and depth:
            depth += {"(": 1, ")": -1}.get(text[j], 0)
            j += 1
        out.append(text[start + 2:j - 1 if not depth else j])
        start = text.find("$(", j)       # outermost only: inner ones are read when the body is parsed
    return out


@dataclass
class _State:
    fetched: bool = False      # something was downloaded earlier in this command line
    saved: set[str] = field(default_factory=set)      # file names (and stems) the download mentioned
    steps: int = 0
    literal_echo: bool = True
    cwd: str | None = None     # where ``cd`` earlier in the line went (None: the hub's own working folder)


def _scan(text: str, dialect: str, state: _State, depth: int) -> str | None:
    """Reason for one piece of shell text (the whole command, or what a wrapper hands to a child shell)."""
    state.steps += 1
    if depth > MAX_DEPTH or state.steps > MAX_STEPS:
        return OPAQUE
    text = _QUOTED_METHOD.sub(r"\1\3\4", text)
    if dialect == "ps":
        text = _ARGUMENT_ARRAY.sub(r"\1\2", _ARRAY_LITERAL.sub(r"\1", text))
    p = _parse(text, dialect, state.literal_echo)
    if p.dynamic_call or (depth and not p.balanced):
        return OPAQUE
    if _METHODS.search(p.bare) or (_STOP_CALL.search(p.bare) and _STOPPABLE.search(p.bare)):
        return METHOD
    if dialect == "cmd" and not p.balanced:
        # read it a second time with the stray quote as plain text: it must not hide what follows
        for st in _parse(text, dialect, state.literal_echo, double_quotes=False).statements:
            found = _statement(st, dialect, state, depth)
            if found:
                return found
    for body in p.nested:
        found = _scan(body, "sh" if dialect == "sh" else "ps", state, depth + 1)
        if found:
            return found
    for st in p.statements:
        found = _statement(st, dialect, state, depth)
        if found:
            return found
        if _FETCH_METHODS.search(" ".join(w.raw for w in st.words)):
            state.fetched = True
    if _FETCH_METHODS.search(p.bare):
        state.fetched = True
    return None


def _strip_prefixes(words: list[_Word], dialect: str) -> list[_Word]:
    """Drop keywords, cmd ``if`` conditions and variable assignments that come before the command word."""
    words = list(words)
    while words:
        v = words[0].val
        low = v.lower()
        if dialect == "cmd" and v[:1] in (",", ";", "=", "@"):     # cmd skips these before a command word
            if v.lstrip(",;=@"):
                words[0] = _Word(words[0].raw.lstrip(",;=@"), v.lstrip(",;=@"))
            else:
                words.pop(0)
        elif low == "for" and any(w.val.lower() == "do" for w in words):
            del words[:next(i for i, w in enumerate(words) if w.val.lower() == "do") + 1]
        elif low in _KEYWORDS or v == "@":
            words.pop(0)
        elif low == "if":
            words.pop(0)
            while words and words[0].val.lower() in ("/i", "not"):
                words.pop(0)
            ops = ("==", "equ", "neq", "lss", "leq", "gtr", "geq")
            if words and words[0].val.lower() in ("exist", "errorlevel", "defined", "cmdextversion"):
                del words[:2]
            elif len(words) > 1 and words[1].val.lower() in ops:
                del words[:3]
            elif words and "==" in words[0].raw:
                del words[:2 if words[0].raw.endswith("==") else 1]
        elif m := re.match(r"^(?:\[[\w.\[\]]+\])?\$[\w:.]+[+\-*/]?=", v):
            rest = v[m.end():]
            if rest:
                words[0] = _Word(rest, rest)
            else:
                words.pop(0)
        elif re.fullmatch(r"(?:\[[\w.\[\]]+\])?\$[\w:.]+", v) and len(words) > 1 and words[1].val in ("=", "+=", "-="):
            del words[:2]
        elif dialect != "ps" and len(words) > 1 and re.match(r"^[A-Za-z_]\w*=", v) and not _PUNCTUATED.match(v):
            words.pop(0)
        else:
            break
    return words


def _name(word: str) -> tuple[str, list[str]]:
    """The bare command name of a command word, plus any switches glued to it (``rd/s/q``)."""
    word = word.strip("\"'`@({ ")
    if "%comspec%" in word.lower():
        return "cmd", []
    glued: list[str] = []
    if m := _ATTACHED.match(word):
        word, glued = m.group(1), [m.group(2)]
    elif m := _PUNCTUATED.match(word):
        word, glued = m.group(1), [word[m.end():]]
    base = re.sub(r"[\"'`]", "", re.split(r"[\\/]+", word.rstrip("\\/"))[-1]).rstrip(". ").lower()
    stem, dot, ext = base.rpartition(".")
    if dot and (ext in ("exe", "com") or (ext in ("cmd", "bat", "ps1") and stem in _SHIMS)):
        base = stem
    return base, glued


def _statement(st: _Statement, dialect: str, state: _State, depth: int) -> str | None:
    state.steps += 1
    if state.steps > MAX_STEPS:
        return OPAQUE
    words = _strip_prefixes(st.words, dialect)
    call = st.call
    if words and words[0].val in (".", "&") and len(words) > 1:
        words, call = words[1:], True
    if not words:
        return None
    head = words[0]
    word = head.val.strip("'`@({ ") if dialect == "cmd" else head.val
    if not word:
        return None
    if dialect == "ps":
        if call:
            if word.startswith("$"):
                return OPAQUE
        elif head.raw[:1] in "\"'$[-@" or word[:1].isdigit():
            return None                      # an expression, not a command
    last = re.split(r"[\\/]+", word)[-1]
    if "%comspec%" not in word.lower() and _DYNAMIC_NAME.search(last):
        if not call and re.match(r"^\$\w+\.", word):
            return None                      # $_.Name -like ... inside a script block
        return OPAQUE
    name, glued = _name(word)
    args = glued + [w.val for w in words[1:]]
    rest = words[1:]
    if state.fetched and (name in state.saved or _runs_something(word, name, args, st.piped)):
        return FETCH_RUN
    low = [a.strip("\"'").lower() for a in args]
    if name in _DOWNLOADERS:
        if any(not a.startswith("-") for a in args):
            state.fetched = True
            for a in low:
                base = re.split(r"[\\/]+", a)[-1]
                if base and not a.startswith("-") and "://" not in a:
                    state.saved |= {base, base.rsplit(".", 1)[0]}
        return None
    if name in ("certutil", "bitsadmin"):
        if any(a.lstrip("-/") in ("delstore", "delkey") for a in low):
            return SYSTEM
        if any(a.lstrip("-/") in ("urlcache", "transfer", "addfile") for a in low):
            state.fetched = True
        return None

    def inner(body: str, as_dialect: str) -> str | None:
        return _scan(body, as_dialect, state, depth + 1)

    def opened(sub: list[_Word], as_dialect: str = dialect, piped: bool = st.piped) -> str | None:
        if depth >= MAX_DEPTH:
            return OPAQUE
        return _statement(_Statement(sub, piped=piped), as_dialect, state, depth + 1) if sub else None

    if low and len(low) == 1 and low[0] in ("/?", "-?", "--help") and name in _ALWAYS:
        return None
    if name in _ALWAYS:
        return _ALWAYS[name]
    if name.startswith("mkfs"):
        return DISK
    if name in _CMDLETS:
        return _CMDLETS[name]
    if re.fullmatch(r"easy_install-\d[\d.]*", name):
        return INSTALL
    m = re.fullmatch(r"([a-z]+)-([a-z]+)", name)
    if m and m.group(1) in _CMDLET_VERBS and name not in _CMDLET_HARMLESS:
        verb, noun = m.groups()
        if noun not in _PROGRAM_NOUNS and (verb not in ("format", "initialize") or noun in _DISK_NOUNS):
            return _CMDLET_VERBS[verb]
    if name in ("cd", "chdir", "pushd", "set-location", "sl", "push-location"):
        target = [a.strip("\"'") for a in args if a.lower() != "/d" and not a.startswith("-")]
        if target and not _DYNAMIC_NAME.search(target[0]):
            state.cwd = os.path.join(state.cwd or "", " ".join(target))
        return None
    if name.endswith((".msi", ".msix", ".appx", ".msixbundle", ".appxbundle", ".msu")):
        return INSTALL

    # ----- wrappers: judge what they run
    if name == "cmd":
        return _cmd(glued, rest, st.piped, inner)
    if name in ("powershell", "pwsh"):
        return _powershell(name, rest, st.piped, inner)
    if name in _SHELLS:
        for i, a in enumerate(low):
            if re.fullmatch(r"-[a-z]*c[a-z]*", a):
                return inner(_unwrap(rest[i + 1:]), "sh")
        if st.piped and (all(a.startswith("-") for a in low) or "-s" in low) and "--version" not in low:
            return OPAQUE
        return None
    if _PYTHON.match(name):
        return _python(rest, st.piped, opened)
    if name in _INLINE:
        for i, w in enumerate(rest):
            found = _INLINE[name].match(w.val)
            if found:
                glued_code = next((x for x in found.groups() if x), "")
                code = _unwrap(_glued(w, glued_code) + rest[i + 1:])
                return OPAQUE if _CODE["node" if name == "node" else "script"].search(code) else None
        return OPAQUE if st.piped and all(a.startswith("-") for a in low) else None
    if name == "wsl":
        return _wsl(rest, inner)
    if name == "ssh":
        i = 0
        while i < len(rest) and rest[i].val.startswith("-"):
            i += 2 if re.fullmatch(r"-[bcDEeFIiJLlmOopQRSWw]", rest[i].val) else 1
        return inner(_unwrap(rest[i + 1:]), "sh") if len(rest) > i + 1 else None
    if name in ("start", "saps", "start-process"):
        return _start(name, [_Word(g, g) for g in glued] + rest, inner)
    if name in _PREFIX_WRAPPERS:
        sub, others = list(rest), []
        while sub:
            a = sub[0].val
            if a.startswith("-") or (name in ("timeout", "winrs") and a.startswith("/")):
                if a in _PREFIX_WRAPPERS[name]:
                    del sub[:2]
                else:
                    del sub[:1]
                    if a.startswith("--") and "=" not in a:
                        others.append(sub[1:])      # an option I do not know: the next word may be its value
            elif (name == "env" and "=" in a) or (name == "timeout" and re.fullmatch(r"\d+(\.\d+)?[smhd]?", a)):
                sub.pop(0)
            else:
                break
        return next((found for found in map(opened, [sub, *others]) if found), None)
    if name in ("wt", "windowsterminal"):
        sub = list(rest)
        while sub:
            a = sub[0].val.lower()
            if a in ("-d", "--startingdirectory", "-p", "--profile", "-w", "--window", "--title", "--tabcolor", "-s",
                     "--size", "--colorscheme"):
                del sub[:2]
            elif a.startswith("-") or a in ("new-tab", "nt", "split-pane", "sp", "focus-tab", "ft"):
                del sub[:1]
            else:
                break
        return opened(sub, "cmd")
    if name == "pcalua":
        program, arguments = "", ""
        for i, a in enumerate(low):
            if a == "-a" and i + 1 < len(rest):
                program = rest[i + 1].val
            elif a == "-c":
                arguments = _unwrap(rest[i + 1:])
        return inner(f'"{program}" {arguments}', "cmd") if program else None
    if name == "call":
        return opened([_Word(g, g) for g in glued] + rest)
    if name == "runas":
        sub = [w for w in rest if not w.val.startswith("/")]
        return inner(_unwrap(sub), "cmd") if sub else None
    if name in ("psexec", "psexec64"):
        sub = list(rest)
        while sub and (sub[0].val.startswith(("-", "\\\\"))):
            del sub[:2 if sub[0].val.lower() in ("-u", "-p", "-w", "-n") else 1]
        return opened(sub, "cmd")
    if name == "forfiles":
        for i, a in enumerate(low):
            if a in ("/c", "-c"):
                return inner(_unwrap(rest[i + 1:]), "cmd")
        return None
    if name in ("invoke-command", "icm"):
        return OPAQUE if any(a.startswith(("$", "[")) for a in args) else None
    if name in ("set-item", "si", "new-item", "ni") and any(re.match(r"(?:-\w+:)?(?:alias|function):", a) for a in low):
        return OPAQUE
    if name == "new-object" and any(a in ("wscript.shell", "shell.application") for a in low):
        return OPAQUE
    if name == "schtasks":
        if "/change" in low and "/disable" in low:
            return TASK
        for i, a in enumerate(low):
            if a == "/tr" and i + 1 < len(rest):
                found = inner(rest[i + 1].val, "cmd")
                if found:
                    return found
    if name in ("set-alias", "new-alias", "sal", "nal", "doskey"):
        for a in args:
            for part in a.split("="):
                target = _name(part)[0] if part.strip("\"' ") else ""
                if target in _ALWAYS or target in _CMDLETS or target.startswith(("remove-", "stop-", "uninstall-")):
                    return OPAQUE
        return None
    if name in ("foreach-object", "foreach", "%"):
        return STOP if any(a in ("delete", "kill", "terminate", "stop", "uninstall") for a in low) else None

    carried = _carried(name, low, rest)
    if carried:
        found = inner(carried, "sh")
        if found:
            return found
    return _arguments(name, args, low, rest, opened, state.cwd)


def _carried(name: str, low: list[str], rest: list[_Word]) -> str | None:
    """Command text handed to another program to run (``git submodule foreach``, ``su -c``, ``docker exec`` ...)."""
    def tail(i: int) -> str | None:
        return _unwrap(rest[i:]) if i < len(rest) else None

    def option(*flags: str) -> str | None:
        return next((tail(i + 1) for i, a in enumerate(low) if a in flags), None)

    def skip(i: int, valued: tuple[str, ...] = ()) -> int:
        while i < len(low) and low[i].startswith("-") and low[i] != "--":
            i += 2 if low[i] in valued else 1
        return i

    if name == "git":
        for group, verb in (("submodule", "foreach"), ("bisect", "run")):
            if group in low and verb in low[low.index(group):]:
                return tail(skip(low.index(verb, low.index(group)) + 1))
        return option("-x", "--exec", "--extcmd") if "rebase" in low or "difftool" in low else None
    if name == "su":
        return option("-c", "--command")
    if name in ("npm", "pnpm") and ("exec" in low or "x" in low):
        return option("-c", "--call")
    if name == "watch":
        return tail(skip(0, ("-n", "--interval")))
    if name == "flock":
        return option("-c", "--command") or tail(skip(0, ("-w", "--timeout")) + 1)
    if name in ("docker", "podman", "kubectl", "oc") and "exec" in low:
        if "--" in low:
            return tail(low.index("--") + 1)
        if name in ("docker", "podman"):
            return tail(skip(low.index("exec") + 1, ("-e", "-u", "-w", "--env", "--user", "--workdir")) + 1)
    return None


def _runs_something(word: str, name: str, args: list[str], piped: bool) -> bool:
    """After a download: is this statement running a program or script?"""
    interpreter = name in _INTERPRETERS or bool(_PYTHON.match(name))
    if _PYTHON.match(name) and "-m" in args[:-1] and args[args.index("-m") + 1] in _DATA_MODULES:
        return False
    if interpreter and piped and any(a in ("-c", "-m", "-e") or not a.startswith("-") for a in args):
        return False                      # the download is only the data a named script reads
    return (interpreter or name in _LAUNCHERS or word.strip("\"'").lower().endswith(_SCRIPT_EXT)
            or "\\" in word or "/" in word)


def _glued(word: _Word, attached: str) -> list[_Word]:
    """The part of ``word`` glued to its option, as a word of its own (with its quotes)."""
    if not attached:
        return []
    cut = len(word.val) - len(attached)
    raw = word.raw[cut:] if word.raw[:cut] == word.val[:cut] else attached
    return [_Word(raw, attached)]


def _unwrap(words: list[_Word]) -> str:
    """The text a child shell receives from the rest of a command line (one surrounding quote pair removed)."""
    s = " ".join(w.raw for w in words).strip()
    if s[:1] in ('"', "'"):
        j = s.rfind(s[0])
        if j > 0:
            return s[1:j] + s[j + 1:]
    return s


def _cmd(glued: list[str], rest: list[_Word], piped: bool, inner) -> str | None:
    words = [_Word(g, g) for g in glued] + list(rest)
    for i, w in enumerate(words):
        plain = w.raw.lstrip(",;=")                  # cmd skips these between the switches
        if not plain:
            continue
        m = re.match(r"^(?:/[A-Za-z?](?::[^/\s\"]*)?)*?/([cCkKrR])(.*)$", plain)
        if m:
            tail = ([_Word(m.group(2), m.group(2))] if m.group(2) else []) + words[i + 1:]
            return inner(_unwrap(tail), "cmd")
        if not plain.startswith("/"):
            return inner(_unwrap(words[i:]), "cmd")
    return OPAQUE if piped else None


_PS_VALUE = ("executionpolicy", "windowstyle", "version", "outputformat", "inputformat", "configurationname",
             "configurationfile", "workingdirectory", "psconsolefile", "settingsfile", "custompipename")
_PS_VALUE_SHORT = frozenset({"ep", "ex", "wd", "wo", "of", "if", "o", "w", "v"})
_PS_SWITCH = ("noprofile", "nologo", "noninteractive", "noexit", "sta", "mta", "login", "interactive", "help",
              "noprofileloadtime")
_PS_SWITCH_SHORT = frozenset({"nop", "nol", "noni", "noe", "l", "i", "h", "?"})


def _powershell(name: str, rest: list[_Word], piped: bool, inner) -> str | None:
    def body(words: list[_Word]) -> str | None:
        text = " ".join(w.raw for w in words).strip()
        if text in ("", "-"):
            return OPAQUE
        # the program's argument parsing: \" is a literal quote, a bare " only groups
        return inner(text.replace('\\"', "\x00").replace('"', "").replace("\x00", '"'), "ps")

    i = 0
    while i < len(rest):
        a = rest[i].val
        if a[:1] not in ("-", "/") or a == "-":
            if a.lower().endswith(".ps1"):
                return None                          # running a script file, like any other program
            return body(rest[i:])
        flag = a.lstrip("-/").lower().split(":")[0]
        if not flag:
            return OPAQUE
        if flag == "ec" or "encodedcommand".startswith(flag) or "encodedarguments" == flag:
            return ENCODED
        if "command".startswith(flag) or "commandwithargs".startswith(flag) or flag == "cwa":
            return body(rest[i + 1:])
        if "file".startswith(flag):
            return OPAQUE if rest[i + 1:i + 2] and rest[i + 1].val == "-" else None
        if flag in _PS_VALUE_SHORT or (len(flag) > 2 and any(v.startswith(flag) for v in _PS_VALUE)):
            i += 2
        elif flag in _PS_SWITCH_SHORT or (len(flag) > 2 and any(v.startswith(flag) for v in _PS_SWITCH)):
            i += 1
        else:
            return OPAQUE
    return OPAQUE if piped else None


def _python(rest: list[_Word], piped: bool, opened) -> str | None:
    i = 0
    while i < len(rest):
        a = rest[i].val
        if a.startswith("--"):
            i += 1
            continue
        if a.startswith("-") and a != "-":
            step = 1
            for k, letter in enumerate(a[1:], 1):               # -Ic"code", -mpip, -Im pip, -X value
                if letter in "cm":
                    tail = _glued(rest[i], a[k + 1:]) + rest[i + 1:]
                    if letter == "m":
                        return opened(tail) if tail else None
                    code = _unwrap(tail)
                    return OPAQUE if _CODE["python"].search(code) or _risky_import(code) else None
                if letter in "WX":
                    step = 1 if a[k + 1:] else 2
                    break
            i += step
            continue
        if a == "-":
            break
        if re.split(r"[\\/]", a)[-1].lower() == "setup.py":
            if any(w.val.lower() in ("install", "develop", "uninstall") for w in rest[i + 1:]):
                return INSTALL
        return None
    return OPAQUE if piped else None


def _wsl(rest: list[_Word], inner) -> str | None:
    i = 0
    while i < len(rest):
        a = rest[i].val.lower()
        if a in ("--unregister",):
            return DISK
        if a in ("--shutdown", "--terminate", "-t"):
            return STOP
        if a in ("--install", "--uninstall", "--update", "--import"):
            return INSTALL
        if a in ("-d", "--distribution", "-u", "--user", "--cd"):
            i += 2
        elif a in ("-e", "--exec", "--"):
            i += 1
            break
        elif a.startswith("-"):
            i += 1
        else:
            break
    tail = rest[i:]
    if not tail:
        return None
    return inner(_unwrap(tail) if len(tail) == 1 else " ".join(w.raw for w in tail), "sh")


def _start(name: str, rest: list[_Word], inner) -> str | None:
    """``start`` / ``Start-Process``: find the program and its arguments and judge them as a command."""
    def flag_of(w: _Word) -> str:
        return w.val.lower().lstrip("-") if w.val.startswith("-") else ""

    def takes_value(f: str) -> bool:
        return len(f) >= 3 and any(p.startswith(f) for p in ("verb", "workingdirectory", "windowstyle", "credential",
                                                             "redirectstandardinput", "redirectstandardoutput",
                                                             "redirectstandarderror"))

    def is_args(f: str) -> bool:
        return bool(f) and ("argumentlist".startswith(f) or f == "args")

    def build(words: list[_Word]) -> str | None:
        program, arguments, i = None, [], 0
        while i < len(words):
            w = words[i]
            f = flag_of(w)
            if takes_value(f):
                i += 2
                continue
            if is_args(f):                  # its value and further pieces of it, up to the next parameter
                if i + 1 < len(words):
                    arguments.append(words[i + 1].raw)
                i += 2
                while i < len(words) and not flag_of(words[i]):
                    arguments.append(words[i].raw)
                    i += 1
                continue
            if len(f) >= 2 and any(p.startswith(f) for p in ("wait", "nonewwindow", "passthru", "filepath")):
                i += 1
                continue
            if program is None:
                if f or (w.val.startswith("/") and len(w.val) <= 10):
                    i += 2 if w.val.lower() in ("/d", "/node", "/affinity") else 1
                    continue
                program = w
            else:
                arguments.append(w.raw)
            i += 1
        if program is None:
            return OPAQUE if arguments else None
        target = program.val.strip("'")
        if target.startswith("$") or _DYNAMIC_NAME.search(re.split(r"[\\/]+", target)[-1]) and "%comspec%" not in target.lower():
            return OPAQUE
        if (_name(target)[0] in _INTERPRETERS and any(a.lstrip("\"'").startswith(("$", "@")) for a in arguments)):
            return OPAQUE
        tail = re.sub(r"[\"']\s*,\s*[\"']?|,\s*[\"']", " ", " ".join(arguments)).strip()
        if tail[:1] in ('"', "'"):
            tail = tail[1:].rstrip(tail[0])
        return inner(f'"{target}" {tail}', "cmd")

    found = build(rest)
    if found:
        return found
    if name == "start" and len(rest) > 1 and rest[0].raw.startswith('"'):
        return build(rest[1:])                      # cmd's start "window title" program
    return None


def _positionals(args: list[str]) -> list[str]:
    out, i = [], 0
    while i < len(args):
        a = args[i].strip("\"'")
        if a in _VALUE_FLAGS:
            i += 2
            continue
        if not a.startswith("-") and not re.fullmatch(r"/[A-Za-z?]+", a):
            out.append(a.lower())
        i += 1
    return out


def _candidates(low: list[str], start: int = 0) -> list[tuple[int, str]]:
    """Every word that could be the subcommand from ``start`` on. A word right after an option may be that option's
    value (``--context prod``, ``--timeout 60``), so it is offered and the search goes on; the first word that cannot
    be a value ends it."""
    out: list[tuple[int, str]] = []
    after_option = False
    for i in range(start, len(low)):
        a = low[i]
        if a.startswith("-"):
            after_option = "=" not in a
            continue
        if a.startswith("+") or re.fullmatch(r"/[a-z?]+", a):       # cargo +nightly
            continue
        out.append((i, a))
        if not after_option:
            break
        after_option = False
    return out


def _arguments(name: str, args: list[str], low: list[str], rest: list[_Word], opened, cwd: str | None) -> str | None:
    """Commands that are only risky with certain arguments."""
    pos = _positionals(args)
    first = pos[0] if pos else ""
    subs = _candidates(low)
    words = {w for _, w in subs} | ({first} if first else set())
    tool = "pip" if re.fullmatch(r"pip\d?(\.\d+)?", name) else name
    own = low[:low.index("--")] if "--" in low else low
    if ("--help" in own and (tool in _PACKAGES or name in ("docker", "podman", "docker-compose", "kubectl", "oc", "dotnet"))
            and not {"run", "exec", "x", "dlx", "create", "init"} & set(pos)):
        return None                                      # it only prints help

    def has(*flags: str) -> bool:
        return any(a in flags for a in low)

    def starts(*prefixes: str) -> bool:
        return any(a.startswith(prefixes) for a in low)

    if name == "git":
        return _git([a.strip("\"'") for a in args], cwd)
    if name == "wslconfig":
        if has("/unregister", "/u"):
            return DISK
        return STOP if has("/terminate", "/t") else None
    if name == "shutdown":
        return None if low in (["/?"], ["/a"], ["-a"], ["--help"]) else POWER
    if name in ("init", "telinit"):
        return POWER if first in ("0", "6") else None
    if name == "systemctl":
        if words & {"poweroff", "reboot", "halt", "suspend", "hibernate", "hybrid-sleep", "kexec", "soft-reboot"}:
            return POWER
        return STOP if words & {"stop", "kill", "disable", "mask", "restart", "try-restart", "isolate", "rescue",
                                "emergency"} else None
    if name == "loginctl":
        return STOP if any(w.startswith(("terminate", "kill")) for w in words) else None
    if name == "service":
        return STOP if any(p in ("stop", "restart") for p in pos[1:]) else None
    if name == "sc":
        words = [a for a in low if not a.startswith("\\\\")]
        sub = words[0] if words else ""
        if sub in ("stop", "delete", "pause", "control", "sdset"):
            return STOP
        return STOP if sub == "config" and any("disabled" in a or a.startswith("binpath") for a in words) else None
    if name == "set-service":
        return STOP if has("stopped", "disabled", "paused") else None
    if name in ("net", "net1"):
        if any(re.fullmatch(r"/del(e|et|ete)?(:.*)?", a) for a in low):
            return SYSTEM
        return STOP if first in ("stop", "pause") else None
    if name == "cmdkey":
        return SYSTEM if starts("/del") else None
    if name == "reg":
        return SYSTEM if first in ("delete", "import", "restore") else None
    if name == "regedit":
        return SYSTEM if has("/s", "-s", "/d") or any(a.endswith(".reg") for a in low) else None
    if name == "schtasks":
        return SYSTEM if has("/delete", "/end", "-delete", "-end") else None
    if name == "crontab":
        return SYSTEM if has("-r") else None
    if name == "wmic":
        verbs = ("terminate", "shutdown", "reboot", "win32shutdown", "delete", "uninstall", "install", "stopservice",
                 "format", "create")
        called = any(a == "call" and b in verbs for a, b in zip(low, low[1:]))
        return "changes the system through WMI (stops, deletes, shuts down or installs)" if called or has("delete") else None
    if name == "vssadmin":
        return DISK if first in ("delete", "resize") else None
    if name == "wbadmin":
        return DISK if first in ("delete", "stop") else None
    if name == "bcdedit":
        return DISK if starts("/delete") else None
    if name == "cipher":
        return DISK if starts("/w") else None
    if name == "fsutil":
        return DISK if has("delete", "deletejournal", "setzerodata") else None
    if name == "mountvol":
        return DISK if has("/d", "/p") else None
    if name == "manage-bde":
        return DISK if has("-off", "-forcerecovery", "-delete") else None
    if name == "dd":
        return DISK if starts("of=") else None
    if name == "dism":
        return INSTALL if starts("/add-", "/remove-", "/enable-feature", "/disable-feature", "/apply-image",
                                 "/uninstall", "/reset") else None
    if name == "find":
        if has("-delete"):
            return DELETE
        for i, a in enumerate(low):
            if a in ("-exec", "-execdir", "-ok", "-okdir"):
                found = opened(rest[i + 1:])
                if found:
                    return found
        return None
    if name == "robocopy":
        return DELETE if has("/mir", "/purge", "/mov", "/move") else None
    if name == "rsync":
        return DELETE if starts("--delete", "--remove-source-files", "--del") else None
    if name in ("docker", "podman", "docker-compose"):
        groups = ("system", "container", "image", "volume", "network", "builder", "compose", "buildx", "stack",
                  "service", "plugin", "context")
        for i, group in ([(-1, "compose")] if name == "docker-compose" else subs):
            if group in ("rm", "rmi", "prune"):
                return DELETE
            if group in ("stop", "kill"):
                return STOP
            if group not in groups:
                continue
            for _, verb in _candidates(low, i + 1):
                if verb in ("rm", "remove", "prune", "down"):
                    return DELETE
                if verb in ("stop", "kill"):
                    return STOP
                if group == "plugin" and verb in ("install", "upgrade"):
                    return INSTALL
        return None
    if name in ("tar", "bsdtar"):
        return DELETE if has("--remove-files") else None
    if name in ("7z", "7za"):
        return DELETE if has("-sdel") else None
    if name == "wevtutil":
        return DELETE if first in ("cl", "clear-log") else None
    if name in ("kubectl", "oc"):
        return DELETE if words & {"delete", "drain"} else None
    if name in ("terraform", "tofu"):
        return DELETE if "destroy" in words or (has("-destroy") and "plan" not in words) else None
    if name in ("aws", "az", "gcloud", "gsutil"):
        # the value of a long option (``--filter-pattern delete``) is not a verb
        flag = re.compile(r"--(?!(?:debug|verbose|quiet|yes|help|recursive|force|dryrun|dry-run|only-show-errors|no-[\w-]+)$)"
                          r"[\w-]+")
        verbs = [a for i, a in enumerate(low) if not a.startswith("-") and not (i and flag.fullmatch(low[i - 1]))]
        if any(p in ("delete", "rm", "rb", "remove", "destroy", "purge") or p.startswith(("delete-", "terminate-"))
               for p in verbs) or has("--delete"):
            return DELETE
        return None
    if name == "gh":
        if any(p in ("delete", "remove") for p in pos):
            return DELETE
    if name == "ollama":
        return DELETE if words & {"rm", "delete"} else None
    if name == "adb":
        for i, word in subs:
            if word in ("install", "install-multiple", "uninstall", "sideload"):
                return INSTALL
            if word == "reboot":
                return POWER
            if word == "shell":
                return opened(rest[i + 1:], "sh")
        return None
    if name == "code":
        return INSTALL if starts("--install-extension", "--uninstall-extension", "--update-extensions") else None
    if name == "make" or name in ("nmake", "gmake", "ninja", "cmake"):
        return INSTALL if any(p in ("install", "uninstall") for p in pos) or has("--install") else None
    if name == "dotnet":
        if words & {"add", "remove"} and "package" in pos:
            return INSTALL
    if name in ("uv", "poetry", "pipenv", "conda", "mamba", "micromamba") and "run" in words:
        i = low.index("run") + 1
        while i < len(rest) and rest[i].val.startswith("-"):
            i += 2 if rest[i].val in ("-n", "--name", "-p", "--prefix", "--with", "--python") else 1
        return opened(rest[i:])
    if name in ("bunx", "uvx"):
        return FETCH_RUN
    runner = next((w for _, w in subs if w in ("exec", "x")), "") if name in ("npm", "pnpm") else ""
    if name == "npx" or runner:
        if has("-y", "--yes", "-p", "--package") or starts("--package="):
            return FETCH_RUN
        i = (low.index(runner) + 1) if runner else 0
        while i < len(rest) and rest[i].val.startswith("-"):
            i += 1
        if i < len(rest) and re.search(r".@[\w.^~*-]+$|^@", rest[i].val):
            return FETCH_RUN
        return opened(rest[i:])
    if tool == "yarn":
        if first == "global":
            pos = pos[1:]
        elif first == "workspace":
            pos = pos[2:]
        elif not pos and not has("--version", "-v", "--help"):
            return INSTALL                           # a bare `yarn` installs
        first = pos[0] if pos else ""
        words |= {first}
    if tool == "winget" and words & {"upgrade", "update"}:
        return INSTALL if len(pos) > 1 or has("--all", "-r", "--id", "-h") else None
    if tool == "pacman":
        return INSTALL if any(re.match(r"^-[SRU](?![sil])", a.strip("\"'")) or a in ("--sync", "--remove", "--upgrade")
                              for a in args) else None
    if tool in ("dpkg", "rpm"):
        return INSTALL if has("-i", "-r", "-p", "-e", "-u", "--install", "--remove", "--purge", "--erase",
                              "--upgrade") or starts("-iv", "-uv") else None
    if tool == "npm" and first == "init" and len(pos) > 1:
        return FETCH_RUN                             # `npm init <name>` downloads create-<name> and runs it
    if words & _PACKAGES.get(tool, frozenset()):
        return INSTALL
    for i, group in subs:
        if any(verb in _PACKAGE_PAIRS.get((tool, group), ()) for _, verb in _candidates(low, i + 1)):
            return INSTALL
    if pos and has("--fix") and "--fix" in _PACKAGE_PAIRS.get((tool, first), ()):
        return INSTALL
    return None


# branch names that end like a file name: release/v1.2.x, release-2.x, v2.0.x, origin/release.next
_RELEASE_BRANCH = re.compile(r"^(?:[\w-]+/)*(?:release|hotfix|support|maintenance|v?\d+(?:\.\d+)*)[\w.-]*\.(?:x|next)$")
# ``git -c`` settings that name a program to run, and the values that run nothing of note
_GIT_PROGRAMS = {"core.pager": frozenset({"", "cat", "less", "more", "true", "false"}),
                 "core.editor": frozenset({"", "true", "false", ":", "cat"}),
                 "core.fsmonitor": frozenset({"", "true", "false", "0", "1"}), "core.sshcommand": frozenset()}


def _on_disk(path: str, base: str | None) -> bool:
    """Does ``path`` exist where the command would run? A network or device path is never touched: it counts as yes."""
    from hub.agent import shellclass
    full = os.path.join(base, path) if base else path
    return True if not shellclass._is_local_path(full) else os.path.lexists(full)


def _git(args: list[str], cwd: str | None = None) -> str | None:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] == "-c" and i + 1 < len(args):
            key, equals, value = args[i + 1].partition("=")
            key = key.lower()
            if equals and (key.startswith("alias.") or (key in _GIT_PROGRAMS
                                                        and value.strip("\"'").lower() not in _GIT_PROGRAMS[key])):
                return OPAQUE
        if args[i] == "-C" and i + 1 < len(args):
            cwd = os.path.join(cwd or "", args[i + 1])
        i += 2 if args[i] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace") else 1
    if i >= len(args):
        return None
    sub, tail = args[i].lower(), args[i + 1:]
    end = tail.index("--") if "--" in tail else len(tail)
    flags = [a for a in tail[:end] if a.startswith("-")]
    pos = [a for a in tail[:end] if not a.startswith("-")]

    def long(*options: str) -> bool:          # git accepts any unambiguous prefix of a long option
        return any(f.startswith("--") and len(f) >= 4 and o.startswith(f.split("=")[0].lower())
                   for f in flags for o in options)

    def short(letter: str) -> bool:
        return any(re.fullmatch(r"-[A-Za-z]+", f) and letter in f for f in flags)

    if sub == "reset":
        return DISCARD if long("--hard", "--merge") else None
    if sub == "clean":
        if short("n") or long("--dry-run"):
            return None
        return DISCARD if short("f") or short("i") or long("--force", "--interactive") else None
    if sub == "checkout":
        if short("f") or short("B") or short("p") or long("--force", "--patch", "--ours", "--theirs",
                                                           "--pathspec-from-file") or tail[end + 1:]:
            return DISCARD
        if short("b") or long("--orphan"):
            return None
        paths = any(p in (".", "..", ":/") or p.startswith(("./", ".\\", ":")) or p.endswith(("/", "\\")) or "*" in p
                    or (re.search(r"\.[A-Za-z][A-Za-z0-9]{0,7}$", p) and not _RELEASE_BRANCH.match(p)) for p in pos)
        return DISCARD if paths or len(pos) > 1 or (pos and _on_disk(pos[0], cwd)) else None
    if sub == "switch":
        return DISCARD if short("f") or short("C") or long("--force", "--discard-changes", "--force-create") else None
    if sub == "restore":
        staged = short("S") or long("--staged")
        worktree = short("W") or long("--worktree")
        if (staged and not worktree) or not tail or tail == ["--help"]:
            return None
        return DISCARD
    if sub == "stash":
        return DISCARD if pos[:1] and pos[0].lower() in ("drop", "clear") else None
    if sub == "branch":
        return DISCARD if short("D") or short("M") or short("C") or short("f") or long("--force") else None
    if sub == "push":
        forced = short("f") or short("d") or long("--force", "--force-with-lease", "--delete", "--mirror", "--prune")
        return DISCARD if forced or any(p.startswith(("+", ":")) for p in pos) else None
    if sub == "rm":
        return None if long("--cached", "--dry-run") or short("n") else DELETE
    if sub == "tag":
        return DISCARD if short("d") or short("f") or long("--delete", "--force") else None
    if sub == "reflog":
        return DISCARD if pos[:1] and pos[0] in ("expire", "delete") else None
    if sub == "gc":
        return DISCARD if any(f.startswith("--prune") for f in flags) else None
    if sub == "prune":
        return None if short("n") or long("--dry-run") else DISCARD
    if sub == "worktree":
        return DELETE if pos[:1] == ["remove"] else None
    if sub == "update-ref":
        return DISCARD if short("d") or long("--delete", "--stdin") else None
    if sub in ("filter-branch", "filter-repo"):
        return DISCARD
    if sub == "read-tree":
        return DISCARD if long("--reset") else None
    if sub == "checkout-index":
        return DISCARD if short("f") or long("--force") else None
    if sub == "config":
        return OPAQUE if any(p.lower().startswith("alias.") for p in pos) and any("!" in a for a in tail) else None
    return None


def reason(command: object, literal_echo: bool = True) -> str | None:
    """Why ``command`` needs the owner's approval whatever it was labelled, or None. A bug here asks (fail closed).
    ``literal_echo``: cmd.exe reads it, so ``; ( )`` after ``echo`` are text."""
    try:
        if not isinstance(command, str) or not command.strip():
            return None
        if len(command) > MAX_LEN:
            return "is too long to check"
        text = unicodedata.normalize("NFKC", command.translate(_TRANSLATE))
        text = "".join(c for c in text if c in "\r\n\t" or unicodedata.category(c) not in ("Cc", "Cf"))
        # cmd.exe sees look-alike quotes and carets as ordinary characters, other shells may not: ask if either
        # reading of the text is risky
        for view in dict.fromkeys((command, text)):
            found = _scan(view, "cmd", _State(literal_echo=literal_echo), 0)
            if found:
                return found
        return None
    except Exception:  # noqa: BLE001 - a classifier bug must fail closed
        return "could not be checked"
