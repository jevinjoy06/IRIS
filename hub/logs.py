"""Hub log file, redaction and structured one-line events.

What this module owns
---------------------
* ``setup_logging()``: a rotating ``hub.log`` (5 MB x 3 files) next to the
  other per-user IRIS state. Console output is unchanged (WARNING and above for
  the ``iris.*`` loggers, exactly what Python printed before).
* ``redact()``: scrubs bearer tokens, ``token=`` query values, the configured
  ``IRIS_TOKEN`` itself and long secret-looking strings. Used by the log
  filter, the REST log API, the markdown export and the CLI.
* ``event()``: one-line ``name key=value ...`` records for the things worth
  grepping: connections, turns, tasks, tool calls, confirmations, auth
  failures, proactive decisions. Per-token streaming is never logged.

Locations: ``%LOCALAPPDATA%\\IRIS\\logs`` on Windows, ``~/.local/state/iris/logs``
elsewhere; ``IRIS_HOME`` puts them in ``<IRIS_HOME>/logs``; ``IRIS_LOG_DIR`` overrides both. ``IRIS_LOG_LEVEL`` (default INFO) sets
the file level. ``IRIS_LOG_TOOL_ARGS=1`` adds (truncated, redacted) tool
arguments to tool-call lines; by default only the tool name, duration and ok
are written.

Standard library only so ``python -m hub log`` works on a half-installed box.
"""
from __future__ import annotations

import logging
import os
import re
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

LOG_FILE_NAME = "hub.log"
MAX_BYTES = 5 * 1024 * 1024
BACKUP_COUNT = 3

_FORMAT = "%(asctime)s %(levelname)-5s %(name)s: %(message)s"

_event_log = logging.getLogger("iris.event")


# --------------------------------------------------------------------------- locations

def log_dir() -> Path:
    override = os.environ.get("IRIS_LOG_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    home = os.environ.get("IRIS_HOME", "").strip()
    if home:  # an isolated hub (tests, QA, portable install) keeps its logs with its data
        return Path(home).expanduser() / "logs"
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "IRIS" / "logs"
    return Path.home() / ".local" / "state" / "iris" / "logs"


def log_path() -> Path:
    return log_dir() / LOG_FILE_NAME


# --------------------------------------------------------------------------- redaction

_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

_OPT_KW = r"(?:key|token|secret|passw(?:or)?d|passwd|pwd|apikey|auth|bearer|credentials?)"
_OPT_KW_SPACE = r"(?:key|token|secret|passw(?:or)?d|passwd|pwd|apikey|bearer|credentials?)"   # no bare "auth": --auth basic

# (pattern, replacement). Order matters: specific shapes first.
_PATTERNS: list[tuple[re.Pattern[str], Any]] = [
    # RULE (ReDoS vs. bypass): a bound may make a pattern cheaper but must NEVER turn a long secret into a
    # non-match. Values/tokens use possessive UNBOUNDED runs (linear: they consume what they match); only
    # the "look-around" spans (keyword suffix, option tokens, whitespace) are capped, and the keyed pattern
    # has an over-cap fallback (_long_key) that redacts the value anyway.
    (re.compile(r"(?i)(authorization\s{0,20}[:=]\s{0,20})((?:bearer|basic|token|digest|negotiate|ntlm)\s{1,20})?[^\s\"',;]++"),
     r"\1\2[redacted]"),
    (re.compile(r"(?i)\bbasic\s{1,20}[A-Za-z0-9+/]{8,}+={0,2}"), "Basic [redacted]"),
    (re.compile(r"(?i)\b((?:set-)?cookie\s{0,20}[:=]\s{0,20})[^\r\n]++"), r"\1[redacted]"),
    # query / form parameters that carry credentials or signatures
    (re.compile(r"(?i)([?&](?:sig|signature|sas|code|auth|key|apikey|api_key|access_token|id_token|secret|"
                r"password|pwd|client_secret|x-amz-signature|x-amz-credential)=)[^&\s\"']++"), r"\1[redacted]"),
    # command-line credentials: curl -u user:pass, --password X, mysql -pPASS, net use ... pass, SecureString
    (re.compile(r"(?i)(\s(?:-u|--user|--proxy-user)[\s=]{1,20})[^\s:\"']++:[^\s\"']++"), r"\1[redacted]"),
    (re.compile(r"(?i)(--?pass(?:word|wd)?[\s=]{1,20})[^\s\"']{3,}+"), r"\1[redacted]"),
    # up to 40 option tokens between the command and -p (token-wise possessive: no catastrophic backtracking)
    (re.compile(r"(?i)(\b(?:mysql\w{0,10}|mariadb|sshpass|7za?|rar|winrar|openssl)\b(?:\s++[^\s|&;]++){0,40}?\s++-p)[^\s\"']{3,}+"),
     r"\1[redacted]"),
    (re.compile(r"(?i)(\bnet\s{1,20}use\b(?:\s++\S++){0,40}?\s++/user:\S++\s++)[^\s/]++"), r"\1[redacted]"),
    (re.compile(r"(?i)(convertto-securestring\s{1,20})(?:\"[^\"\r\n]*+\"|'[^'\r\n]*+'|\S++)"), r"\1[redacted]"),
    # JWT: once the eyJ prefix is seen the whole dotted token (any segment length) is redacted
    (re.compile(r"\beyJ[A-Za-z0-9_.-]{8,}+"), "[redacted]"),
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]{0,20}+://[^\s/:@]++:)[^\s/@]++(@)"), r"\1[redacted]\2"),
    (re.compile(r"(?i)\bbearer\s{1,20}[A-Za-z0-9._~+/=-]{8,}+"), "Bearer [redacted]"),
    (re.compile(r"(?i)([?&]token=)[^&\s\"']++"), r"\1[redacted]"),
    (re.compile(r"(?i)\b((?:iris_)?token|api[_-]?key|secret|password|passwd|passphrase|passcode|client_secret|"
                r"access_token|refresh_token|hub_token|auth_token|session_token|id_token|signing_key|private_key)"
                r"(\s{0,10}(?:\x5c{0,3}[\"'])?\s{0,10}[:=]\s{0,10}(?:\x5c{0,3}[\"'])?)"   # also JSON-in-JSON: \"key\": \"v\"
                r"(?:[^\s\"',;&}\x5c]|\x5c(?![\"']))++"), r"\1\2[redacted]"),
    # --token X / --api-key=X / --secret X style CLI flags
    (re.compile(r"(?i)((?<![\w-])--?(?:token|api[_-]?key|secret|access[_-]?token|auth[_-]?token|passphrase)[\s=]{1,20})[^\s\"']{3,}+"),
     r"\1[redacted]"),
    (re.compile(r"\b(?:sk|pk|rk|ghp|gho|ghs|github_pat|tvly|irt_|idc_|xox[abprs]|AIza|AKIA|ASIA)[-_A-Za-z0-9]{16,}+"),
     "[redacted]"),
    # connector credentials: Google access (ya29.) / refresh (1//0) tokens, Canvas API tokens (<id>~<64 chars>)
    (re.compile(r"\bya29\.[A-Za-z0-9_.-]{16,}+"), "[redacted]"),
    (re.compile(r"(?<![A-Za-z0-9/])1//0[A-Za-z0-9_-]{16,}+"), "[redacted]"),
    (re.compile(r"\b\d{1,8}~[A-Za-z0-9]{32,}+"), "[redacted]"),
    # secret-address calendar feeds: the path segment after /feeds/ (or /ical/) is the credential
    (re.compile(r"(?i)(/(?:feeds|ical)/)[A-Za-z0-9_%~.-]{12,}+"), r"\1[redacted]"),
    # IRIS OAuth access / owner-session tokens: iat1.<payload>.<sig>, ios1.<payload>.<sig>
    (re.compile(r"\b(?:iat1|ios1)\.[A-Za-z0-9_.-]{8,}+"), "[redacted]"),
    # SA-W2b L6: option-style secrets whose NAME is a bare key word: --key=V, /key=V, -k=V, --license-key=V,
    # --api-key V, SECRET_KEY=V. The name must END with the key word ("--key-file path" is not a secret, "--monkey=" is
    # not a key). Segments are alnum runs joined by - or _ (unambiguous, so linear); values are possessive runs.
    (re.compile(r"(?i)((?<![\w-])(?:--?|/)(?:(?:[a-z0-9]{1,20}[_-]){0,4}" + _OPT_KW + r"|k)[=:]\s{0,3}[\"']?)"
                r"(?![\[<]redacted)[^\s\"',;&}]{6,}+"), r"\1[redacted]"),
    (re.compile(r"(?i)((?<![\w-])--?(?:[a-z0-9]{1,20}[_-]){0,4}" + _OPT_KW_SPACE + r"\s{1,20})"
                r"(?![-\[<])[^\s\"',;&}]{6,}+"), r"\1[redacted]"),
    (re.compile(r"(?i)((?<![\w-])(?:--?|/)?(?:[a-z0-9]{1,20}[_-]){0,4}"
                r"(?:(?:secret|private|api|license|access|signing|auth|client|master)[_-]?key|credentials?)"
                r"\s{0,3}[=:]\s{0,3}[\"']?)(?![\[<]redacted)[^\s\"',;&}]{6,}+"), r"\1[redacted]"),
]
_SECRETISH_WORD = re.compile(r"(?i)token|secret|passw|pwd|api[_-]?key|private[_-]?key|access[_-]?key|auth|credential|cookie|session[_-]?id|bearer|signature")
# A key NAME longer than the keyed patterns' look-around cap, e.g. "<300 chars>token=VALUE": redact the value.
_LONG_KEY = re.compile(r"(?<![A-Za-z0-9_.\-])([A-Za-z0-9_.\-]{200,}+[\"']?\s{0,10}[:=]\s{0,10}[\"']?)[^\s\"',;&}]{4,}+")


def _long_key(m: "re.Match[str]") -> str:
    return m.group(1) + "[redacted]" if _SECRETISH_WORD.search(m.group(1)) else m.group(0)


PEM_WINDOW = 16 * 1024   # a realistic key is well under this; anything past it stays visible


def _redact_pem(text: str, output: bool = False) -> str:
    """Private keys / certificates (FINAL design). (A) BEGIN..END within 200 KB with no shell metacharacter
    between is redacted whole. Otherwise (B): only what is plausibly key material after BEGIN is redacted:
    base64 tokens, RFC1421 header lines (Proc-Type, DEK-Info, Version, Comment, Hash), each on a NEW line
    (real newline or a literal backslash-n / backslash-r-backslash-n escape from JSON), indentation, a log
    timestamp/level prefix, or a space-joined run of pure base64 (at least 64 chars with one 20+ char token).
    The body ends at the first thing that is not key material (shell metacharacters ; | & $ ` ( ) < > never
    qualify), so a planted BEGIN cannot hide the rest of a command or log. The END line is part of the block only
    when it begins exactly where the body stops; otherwise it stays visible. Every redaction leaves a counted
    ``[redacted private key: N chars]`` marker."""
    out: list[str] = []
    pos = 0
    next_end: int | None = None      # first END marker / first shell metacharacter at or after the BEGIN (cached: linear)
    next_meta: int | None = None
    while True:
        m = _PEM_BEGIN.search(text, pos)
        if m is None:
            out.append(text[pos:])
            return "".join(out)
        out.append(text[pos:m.start()])
        i = m.end()
        if next_end is not None and 0 <= next_end < i:
            next_end = None
        if next_end is None:
            next_end = text.find("-----END", i)
        if next_meta is not None and 0 <= next_meta < i:
            next_meta = None
        if next_meta is None:
            mm = _PEM_META.search(text, i)
            next_meta = mm.start() if mm else -1
        end = -1
        if 0 <= next_end - i <= 200_000 and not (0 <= next_meta < next_end):
            # (A) END within 200 KB, no metacharacter between, and EVERY line between is key-shaped (a base64
            # token or RFC1421 header behind an optional timestamp/indent): the whole block, any size.
            j = i
            sp = _PEM_SPACED.match(text, j, next_end)
            if sp is not None and len(sp.group(0)) >= 64 and _PEM_TOKEN20.search(sp.group(0)):
                j = sp.end()
            j = _PEM_BODY.match(text, j, next_end).end()
            e = _PEM_END.match(text, j)
            if e is not None and e.start("endm") == next_end:
                end = e.end()
        if end < 0:
            # (B) strict line-by-line path (see docstring); the 16 KB window applies only here
            limit = min(len(text), i + PEM_WINDOW)
            sp = _PEM_SPACED.match(text, i, limit)
            if sp is not None and len(sp.group(0)) >= 64 and _PEM_TOKEN20.search(sp.group(0)):
                i = sp.end()
            i = _PEM_BODY.match(text, i, limit).end()
            if output:   # (C) command output: base64-looking lines (>= 64 chars) that follow are key material too
                i = _PEM_LONGLINES.match(text, i, limit).end()
            e = _PEM_END.match(text, i)
            end = e.end() if e is not None else i
        out.append(f"[redacted private key: {end - m.start()} chars]")
        pos = end


_PEM_BEGIN = re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}?(?:PRIVATE KEY|CERTIFICATE|PGP PRIVATE KEY BLOCK)-----")
_PEM_NL = r"(?:\r?\n|\\r\\n|\\n)"
_PEM_SPACED = re.compile(r"(?:[ \t]++[A-Za-z0-9+/=]++)++")
_PEM_TOKEN20 = re.compile(r"[A-Za-z0-9+/=]{20}")
# optional per-line log prefix: date, optional time, optional level (no metacharacters possible)
_PEM_PREFIX = r"(?:\d{4}-\d\d-\d\d(?:[T ][0-9:.,+Z-]{1,35}+)?[ \t]++(?:[A-Za-z]{3,8}+:?[ \t]++)?)"
_PEM_BODY = re.compile(
    r"(?:(?:" + _PEM_NL + r"[ \t]*+)++"                                            # every element starts a new line
    + _PEM_PREFIX + r"?(?:"
    r"[A-Za-z0-9+/=]{20,}+"                                                        # a full base64 token
    r"|(?:Proc-Type|DEK-Info|Version|Comment|Hash):[ \t]*+[A-Za-z0-9,.\- ]*+"      # RFC1421 header
    r"|(?=[A-Za-z0-9+/=]{4,19}(?![A-Za-z0-9+/=]))(?=[A-Za-z0-9+/]*[=+/0-9])[A-Za-z0-9+/=]++"   # short last line
    r"))*+")
_PEM_META = re.compile(r"[;|&$`()<>]")
_PEM_LONGLINES = re.compile(r"(?:\r?\n[ \t]*+" + _PEM_PREFIX + r"?[A-Za-z0-9+/=]{64,}+)*+")   # real newline per line
_PEM_END = re.compile(r"(?:[ \t]|\r?\n|\\r|\\n)*+(?:" + _PEM_PREFIX + r")?(?P<endm>-----END) [A-Z0-9 ]{0,40}?-----")
_LONG_SECRET = re.compile(r"[A-Za-z0-9_\-+/=]{32,}")


def _secret_values() -> list[str]:
    vals: list[str] = []
    for name in ("IRIS_TOKEN", "HUB_TOKEN"):
        v = os.environ.get(name, "").strip()
        if len(v) >= 8:
            vals.append(v)
    try:    # connector credentials held in the SecretStore (hub/connectors/secrets.py)
        import sys as _sys
        _store = _sys.modules.get("hub.connectors.secrets")
        if _store is not None:
            vals.extend(_store.redaction_values())
    except Exception:  # noqa: BLE001 - redaction must never raise
        pass
    return vals


def _looks_secret(s: str) -> bool:
    """A 32+ char run is only treated as a secret if it mixes letters and digits,
    is not a UUID and does not look like a path/URL fragment."""
    if _UUID.match(s):
        return False
    if not (re.search(r"[A-Za-z]", s) and re.search(r"\d", s)):
        return False
    if s.count("/") > 2:
        return False
    return True


# --------------------------------------------------------------------------- sanitising

# Text in the log and transcripts comes from models, tools, web pages, e-mails
# and window titles, so it may be hostile. Before it reaches a terminal or an
# export file, whole terminal escape sequences are removed and every other
# control or invisible-formatting character becomes a visible marker. Newline
# and tab stay.
_ESC_SEQ = re.compile(
    "(?:\x1b\\[|\x9b)[0-?]{0,64}[ -/]{0,16}[@-~]"                       # CSI (final byte ends it)
    "|(?:\x1b\\]|\x9d)[^\x07\x1b\x9c]{0,256}(?:\x07|\x1b\\\\|\x9c)"  # OSC: terminator REQUIRED
    "|(?:\x1bP|\x1bX|\x1b\\^|\x1b_|[\x90\x98\x9e\x9f])[^\x1b\x9c]{0,256}(?:\x1b\\\\|\x9c)"  # DCS/SOS/PM/APC
    "|\x1b[@-OQ-WYZ\\\\]"                                       # two-byte escapes
)
_CONTROLS = re.compile(
    "[\x00-\x08\x0b-\x1f\x7f-\x9f؜​-‏  "
    "‪-‮⁠-⁩﻿]"
)


def _visible(m: re.Match) -> str:
    n = ord(m.group())
    return f"\\x{n:02x}" if n < 256 else f"\\u{n:04x}"


def sanitize(text: Any) -> Any:
    """Make untrusted text inert for terminals and exported files."""
    if not isinstance(text, str) or not text:
        return text
    text = _ESC_SEQ.sub("[esc]", text)  # visible placeholder: tampering stays evident
    text = text.replace("\r\n", "\n")
    return _CONTROLS.sub(_visible, text)


def redact(text: Any) -> Any:
    """Return ``text`` sanitised and with secrets masked. Non-strings pass through."""
    if not isinstance(text, str) or not text:
        return text
    text = sanitize(text)
    for v in _secret_values():
        if v in text:
            text = text.replace(v, "[redacted]")
    return _chunked(_redact_pem(text), _redact_chunk)


def _redact_chunk(text: str) -> str:
    for pat, repl in _PATTERNS:
        text = pat.sub(repl, text)
    text = _LONG_KEY.sub(_long_key, text)
    return _LONG_SECRET.sub(lambda m: "[redacted]" if _looks_secret(m.group(0)) else m.group(0), text)


REDACT_CHUNK = 0   # kept for tests/imports: redaction is NOT chunked. Cutting text into pieces let a secret
# straddle a cut (and a piece-local redaction of "Bearer" hid the following token from a seam re-scan), so
# instead every pattern is linear on its own: possessive unbounded runs for values, capped look-around only.


def _chunked(text: str, fn) -> str:
    return fn(text)


def oneline(text: Any, limit: int | None = None) -> str:
    """Untrusted value -> a single safe line: sanitised, redacted, newlines shown
    as a literal \\n (so a value can never start a forged line), then clipped."""
    t = redact("" if text is None else str(text)).strip()
    t = t.replace("\n", "\\n").replace("\t", " ")
    if limit is not None and len(t) > limit:
        t = t[: max(1, limit - 1)].rstrip() + "…"
    return t


def redact_obj(obj: Any) -> Any:
    """Redact every string inside a JSON-like structure (returns a new object)."""
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, dict):
        return {k: redact_obj(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact_obj(v) for v in obj]
    return obj


class RedactionFilter(logging.Filter):
    """Masks secrets in the fully formatted message (so %-args are covered too)."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            red = redact(msg).replace("\n", "\\n")  # one record, one line: no forged log lines
            if red != msg:
                record.msg, record.args = red, None
            if record.exc_text:
                record.exc_text = redact(record.exc_text)
        except Exception:  # noqa: BLE001 - redaction must never break logging
            pass
        return True


# --------------------------------------------------------------------------- structured events

def _fmt_value(v: Any) -> str:
    s = "-" if v is None else str(v)
    s = s.replace("\r", " ").replace("\n", " ")
    if len(s) > 200:
        s = s[:200] + "..."
    if not s or re.search(r"[\s=\"]", s):
        s = '"' + s.replace('"', "'") + '"'
    return s


def event(name: str, /, level: int = logging.INFO, **fields: Any) -> None:
    """One structured line: ``name key=value key=value``. Never raises."""
    try:
        parts = [name] + [f"{k}={_fmt_value(v)}" for k, v in fields.items() if v is not None]
        _event_log.log(level, " ".join(parts))
    except Exception:  # noqa: BLE001
        pass


def tool_args_enabled() -> bool:
    return os.environ.get("IRIS_LOG_TOOL_ARGS", "").strip().lower() in ("1", "true", "yes", "on")


def short_id(value: str | None) -> str | None:
    return value[:8] if value else value


# Activity hook (called from hub/events.py): turn the activity stream into log lines.
_NOTABLE_THOUGHTS = ("Retrying", "Continuing on", "Still working", "Replaced", "Nudged")


def log_activity(event_dict: dict) -> None:
    try:
        kind = event_dict.get("kind")
        data = event_dict.get("data") or {}
        sid = short_id(event_dict.get("session_id"))
        tid = short_id(event_dict.get("task_id"))
        if kind == "task_started":
            event("task.start", session=sid, task=tid, source=data.get("source"),
                  goal=event_dict.get("title"))
        elif kind in ("task_finished", "task_failed"):
            ok = event_dict.get("ok")
            event("task.finish", logging.INFO if ok else logging.WARNING, session=sid, task=tid,
                  outcome=event_dict.get("outcome") or data.get("outcome"),
                  steps=data.get("steps"), duration_s=data.get("duration_s"),
                  served_by=data.get("model"), fell_back_from=data.get("fell_back_from"))
        elif kind == "step_started":
            if tool_args_enabled():
                event("tool.args", task=tid, tool=event_dict.get("tool"),
                      args=str(redact_obj(data.get("args")))[:300])
        elif kind == "step_result":
            ok = event_dict.get("ok")
            event("tool.call", logging.INFO if ok else logging.WARNING, session=sid, task=tid,
                  tool=event_dict.get("tool"), ok=ok, duration_s=data.get("duration_s"),
                  declined=True if data.get("declined") else None)
        elif kind == "proactive":
            event("proactive.decision", title=event_dict.get("title"),
                  decision=data.get("decision") or data.get("action"),
                  suppressed=data.get("suppressed"))
        elif kind == "thought" and str(event_dict.get("title", "")).startswith(_NOTABLE_THOUGHTS):
            event("model.note", logging.WARNING, session=sid, task=tid,
                  note=event_dict.get("title"), detail=event_dict.get("detail"))
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------------- setup

_configured: dict[str, Any] = {"path": None}


def _skip_file_logging() -> bool:
    # Tests must not write into the user's real log directory.
    return "PYTEST_CURRENT_TEST" in os.environ and not os.environ.get("IRIS_LOG_DIR")


def setup_logging() -> Path | None:
    """Idempotently attach the rotating file handler. Returns the log path, or
    None if file logging is unavailable (the hub keeps running on console only)."""
    if _configured["path"] is not None:
        return _configured["path"]
    if _skip_file_logging():
        return None
    iris = logging.getLogger("iris")
    level_name = os.environ.get("IRIS_LOG_LEVEL", "INFO").strip().upper() or "INFO"
    level = getattr(logging, level_name, logging.INFO)
    if not isinstance(level, int):
        level = logging.INFO
    try:
        directory = log_dir()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / LOG_FILE_NAME
        handler = RotatingFileHandler(path, maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT,
                                      encoding="utf-8", delay=False)
    except OSError as e:
        print(f"[logs] file logging disabled ({e})", file=sys.stderr, flush=True)
        _configured["path"] = None
        return None
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter(_FORMAT))
    handler.addFilter(RedactionFilter())
    handler._iris_file = True  # type: ignore[attr-defined]

    # Before this, iris.* records reached Python's last-resort stderr handler at
    # WARNING. Giving the logger a file handler would silence that, so keep an
    # equivalent console handler to leave the console exactly as it was.
    console = logging.StreamHandler()
    console.setLevel(logging.WARNING)
    console.setFormatter(logging.Formatter("%(levelname)s:%(name)s:%(message)s"))
    console.addFilter(RedactionFilter())
    console._iris_console = True  # type: ignore[attr-defined]

    iris.setLevel(min(level, logging.WARNING))
    iris.addHandler(console)
    iris.addHandler(handler)
    iris.propagate = False
    for name in ("uvicorn.error",):  # startup/shutdown + server errors
        lg = logging.getLogger(name)
        lg.addHandler(handler)
    _configured["path"] = path
    event("hub.logging", path=str(path), level=level_name)
    return path


def teardown_logging() -> None:
    """Detach handlers (tests, and so a Windows temp dir can be removed)."""
    iris = logging.getLogger("iris")
    for lg in (iris, logging.getLogger("uvicorn.error")):
        for h in list(lg.handlers):
            if getattr(h, "_iris_file", False) or getattr(h, "_iris_console", False):
                lg.removeHandler(h)
                try:
                    h.close()
                except Exception:  # noqa: BLE001
                    pass
    iris.propagate = True
    _configured["path"] = None


# --------------------------------------------------------------------------- command-output redaction
#
# Output of shell commands goes to the model and the UI. Unlike ``redact`` this does NOT blank every long
# alphanumeric run (that would eat file hashes, GUIDs, base64 payloads the user asked for): it masks secret
# VALUES by what they are or what they sit next to.

# Keyword first (the text before it is kept as-is, so it needs no leading wildcard: that was quadratic).
_KEYED_VALUE = re.compile(
    r"(?i)((?:token|secret|passw(?:or)?d|passwd|pwd|api[_-]?key|apikey|private[_-]?key|"
    r"access[_-]?key|auth|credential|cookie|session[_-]?id|bearer|signature)[A-Za-z0-9_.\-]{0,199}+"
    r"[\"']?\s{0,10}[:=]\s{0,10}[\"']?)(?!\[redacted\])[^\s\"',;&}]{4,}+")   # longer key names: _LONG_KEY
_URL_CRED = re.compile(r"(?i)\b([a-z][a-z0-9+.-]{0,20}+://[^\s/:@]++:)[^\s/@]++(@)")
_JWT = re.compile(r"\beyJ[A-Za-z0-9_.-]{8,}+")
_SECRET_ENV_NAME = re.compile(r"(?i)(?:token|secret|passw(?:or)?d|pwd|api[_-]?key|private[_-]?key|credential|auth)")


def _env_secret_values() -> list[str]:
    vals: list[str] = []
    for name, v in os.environ.items():
        if _SECRET_ENV_NAME.search(name) and len(v.strip()) >= 8:
            vals.append(v.strip())
    vals.extend(_secret_values())
    return sorted(set(vals), key=len, reverse=True)


def redact_output(text: Any) -> Any:
    """Mask secret-looking values in command output (non-strings pass through)."""
    if not isinstance(text, str) or not text:
        return text
    for v in _env_secret_values():
        if v in text:
            text = text.replace(v, "[redacted]")
    text = _redact_pem(text, output=True)      # whole text first: a key spans many lines (and may be unterminated)
    return _chunked(text, _redact_output_chunk)


def _redact_output_chunk(text: str) -> str:
    text = _URL_CRED.sub(r"\1[redacted]\2", text)
    text = _JWT.sub("[redacted]", text)
    for pat, repl in _PATTERNS:
        text = pat.sub(repl, text)
    text = _LONG_KEY.sub(_long_key, text)
    return _KEYED_VALUE.sub(r"\1[redacted]", text)


def redact_command_result(result: Any) -> Any:
    """Redact every string field of a shell/python tool result (stdout, stderr, error, ...)."""
    if isinstance(result, dict):
        return {k: (redact_output(v) if isinstance(v, str) else redact_command_result(v)
                    if isinstance(v, (dict, list)) else v) for k, v in result.items()}
    if isinstance(result, list):
        return [redact_output(v) if isinstance(v, str) else redact_command_result(v) for v in result]
    return result
