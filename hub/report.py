"""``python -m hub report``: one zip a user can attach to a bug report.

Contents (everything passed through ``hub.logs.redact`` first): the tail of the hub log, the doctor
results, and version info. No database, no .env, no conversation content beyond what the log holds.
"""
from __future__ import annotations

import argparse
import json
import platform
import sys
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Callable

from hub import diag_redact, logs, paths
from hub.version import PROTOCOL, get_version

MAX_LOG_LINES = 2000


def default_out_dir() -> Path:
    return paths.data_dir() / "reports"


def _default_log() -> Path:
    return logs.log_path()


def _default_doctor():
    from hub import doctor
    return doctor.run_checks()


def _tail(path: Path, n: int) -> str:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return f"(no log file at {path.name})" + chr(10)
    return chr(10).join(lines[-n:]) + chr(10)


MANIFEST_HEAD = (
    "IRIS diagnostics file", "",
    "What is in this zip (every file was scrubbed before it was written):",
)
# name -> plain description. A file the build could not make is simply absent and listed under "not available".
DESCRIPTIONS = {
    "versions.json": "app and system versions",
    "doctor.json": "the results of the self-check (pass/warn/fail with short details)",
    "hub.log.tail": "the end of the hub's activity log",
    "client.log.tail": "the end of the app's own log from the device that made this file",
    "safe_mode.json": "whether safe mode is on",
    "settings.json": "on/off and number settings only (no text settings)",
    "health_incidents.json": "health incidents from the last 7 days",
    "personal_model.json": "personal-model switches and COUNTS only (never what IRIS learned)",
}
NOT_INCLUDED = (
    "Never included: your conversations, memories, notes, e-mails, calendar, files, prompts, the database,",
    "keys, tokens, passwords. Removed from the text above: e-mail addresses, IP and MAC addresses, computer and",
    "network names, the user name in file paths, and the contents of any prompt/message/memory field.",
    "Please open the files and look before you send them. Nothing is uploaded; you choose where this goes.",
)


def _settings_summary() -> dict:
    """Only bool/int settings: free-text settings (places, courses, repos) can name the owner's life."""
    try:
        from hub import settings
        return {k: v for k, v in settings.get_all().items() if isinstance(v, (bool, int)) and not isinstance(v, str)}
    except Exception as exc:  # noqa: BLE001
        return {"error": f"settings unavailable: {type(exc).__name__}"}


def _safe_mode_summary() -> dict:
    try:
        from hub import safe_mode
        st = safe_mode.status()
        return {"active": bool(st.get("active")), "disabled": st.get("disabled", [])}
    except Exception as exc:  # noqa: BLE001
        return {"error": f"safe mode status unavailable: {type(exc).__name__}"}


def _personal_model_summary() -> dict:
    """Counts and on/off words only: ``status.read_status`` returns no statement, value or evidence text by construction."""
    try:
        from hub import personal_status as status
        return status.read_status()
    except Exception as exc:  # noqa: BLE001
        return {"error": f"personal model status unavailable: {type(exc).__name__}"}


def _incidents_default() -> object | None:
    return None    # R4-05a (health monitor) plugs in here: return a JSON-able list of the last 7 days


def collect_parts(*, log_file: Path | None = None, doctor_fn: Callable[[], list] | None = None,
                  max_log_lines: int = MAX_LOG_LINES, client_log: str | Path | None = None,
                  incidents_fn: Callable[[], object] | None = None) -> dict[str, str]:
    """Build every file's text, fully scrubbed (``hub.diag_redact``). Pure of the filesystem except for reads."""
    try:
        from hub import doctor
        doc = doctor.to_json((doctor_fn or _default_doctor)())
    except Exception as exc:  # noqa: BLE001 - a broken doctor is itself useful evidence
        doc = {"error": f"doctor failed: {exc}"}
    versions = {"hub": get_version(), "protocol": PROTOCOL, "python": sys.version.split()[0],
                "platform": platform.platform()}
    doc = diag_redact.scrub_obj(doc)       # structured values first: JSON escaping would hide a quoted prompt
    parts = {
        "versions.json": json.dumps(versions, indent=2),
        "doctor.json": json.dumps(doc, indent=2, default=str),
        "hub.log.tail": _tail(log_file or _default_log(), max_log_lines),
        "safe_mode.json": json.dumps(_safe_mode_summary(), indent=2),
        "settings.json": json.dumps(_settings_summary(), indent=2, default=str),
        "personal_model.json": json.dumps(_personal_model_summary(), indent=2, default=str),
    }
    if client_log:
        if isinstance(client_log, Path):
            client_log = _tail(client_log, max_log_lines)
        parts["client.log.tail"] = chr(10).join(str(client_log).splitlines()[-max_log_lines:]) + chr(10)
    try:
        inc = (incidents_fn or _incidents_default)()
        if inc is not None:
            parts["health_incidents.json"] = json.dumps(diag_redact.scrub_obj(inc), indent=2, default=str)
    except Exception as exc:  # noqa: BLE001
        parts["health_incidents.json"] = json.dumps({"error": f"incidents unavailable: {type(exc).__name__}"})
    return {name: diag_redact.scrub(body) for name, body in parts.items()}


def manifest(names: list[str], stamp: str) -> str:
    lines = list(MANIFEST_HEAD)
    lines += [f"  {n}: {DESCRIPTIONS.get(n, 'extra information')}" for n in names]
    missing = [n for n in DESCRIPTIONS if n not in names]
    if missing:
        lines += ["", "Not available in this file: " + ", ".join(missing)]
    lines += [""] + list(NOT_INCLUDED) + ["", f"Made: {stamp}"]
    return chr(10).join(lines) + chr(10)


def build_report(out_dir: Path | None = None, *, log_file: Path | None = None,
                 doctor_fn: Callable[[], list] | None = None, now: datetime | None = None,
                 max_log_lines: int = MAX_LOG_LINES, client_log: str | Path | None = None,
                 incidents_fn: Callable[[], object] | None = None) -> Path:
    out_dir = Path(out_dir) if out_dir else default_out_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    parts = collect_parts(log_file=log_file, doctor_fn=doctor_fn, max_log_lines=max_log_lines,
                          client_log=client_log, incidents_fn=incidents_fn)
    parts["MANIFEST.txt"] = manifest(list(parts), stamp)
    final = out_dir / f"iris-report-{stamp}.zip"
    tmp = final.with_suffix(".zip.tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for name in ("MANIFEST.txt", *[n for n in parts if n != "MANIFEST.txt"]):
            z.writestr(name, parts[name])
    tmp.replace(final)
    return final


def prune(out_dir: Path, keep: int = 10) -> None:
    """Keep only the newest ``keep`` report zips (and drop stale .tmp files) so repeated calls cannot fill the disk."""
    try:
        zips = sorted(out_dir.glob("iris-report-*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in zips[keep:] + list(out_dir.glob("iris-report-*.zip.tmp")):
            old.unlink(missing_ok=True)
    except OSError:
        pass


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m hub report", description="Write a redacted bug-report bundle.")
    ap.add_argument("--out", type=Path, help="output directory (default: <data dir>/reports)")
    args = ap.parse_args(argv)
    try:
        print(f"report written: {build_report(args.out)}")
        return 0
    except OSError as exc:
        print(f"report error: {exc}", file=sys.stderr)
        return 1
