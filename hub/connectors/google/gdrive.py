"""Drive + Docs: search/list/read text (untrusted), create doc, append to doc, upload small file, share.

Sharing is deliberately narrow: named people only (type=user), at most 3, never 'anyone with the link'
or a whole domain. There is no delete, no permission removal, no ownership transfer.
"""
from __future__ import annotations

import json
import re
import secrets
from typing import Any

from hub.connectors.google import config as cfg
from hub.connectors.google import util
from hub.connectors.google.account import GoogleAccount
from hub.connectors.google.errors import ApiFailure, ToolInputError

_FID = re.compile(r"^[A-Za-z0-9_\-]{5,128}$|^[A-Za-z0-9_\-]{1,128}$")
DOC_MIME = "application/vnd.google-apps.document"
SHEET_MIME = "application/vnd.google-apps.spreadsheet"
KINDS = {"doc": DOC_MIME, "sheet": SHEET_MIME, "folder": "application/vnd.google-apps.folder",
         "pdf": "application/pdf", "slides": "application/vnd.google-apps.presentation"}
TEXT_MIMES = ("text/", "application/json", "application/xml")
ROLES = ("reader", "commenter", "writer")
MAX_SHARE = 3
MAX_READ_BYTES = 1024 * 1024


def check_id(file_id: Any, key: str = "file_id") -> str:
    if not isinstance(file_id, str) or not _FID.match(file_id):
        raise ToolInputError(f"'{key}' is required (take it from gdrive_search).")
    return file_id


def _q(text: str) -> str:
    return text.replace("\\", "\\\\").replace("'", "\\'")


def normalize(f: dict) -> dict:
    return {"id": f.get("id", ""), "name": util.cap(f.get("name", ""), 200), "type": f.get("mimeType", ""),
            "modified": f.get("modifiedTime"), "link": f.get("webViewLink"),
            "owners": [o.get("emailAddress", "") for o in f.get("owners") or []][:3]}


def search(acct: GoogleAccount, args: dict) -> list[dict]:
    query = util.as_text(args, "query", max_len=200, single_line=True)
    kind = str(args.get("kind") or "").strip().lower()
    if kind and kind not in KINDS:
        raise ToolInputError(f"'kind' must be one of: {', '.join(KINDS)}.")
    parts = ["trashed = false"]
    if query:
        parts.append(f"(name contains '{_q(query)}' or fullText contains '{_q(query)}')")
    if kind:
        parts.append(f"mimeType = '{KINDS[kind]}'")
    limit = util.clamp(args.get("max"), 15, 1, 50)
    items = acct.paged("drive", "/files", params={
        "q": " and ".join(parts), "pageSize": min(100, limit), "orderBy": "modifiedTime desc",
        "fields": "nextPageToken,files(id,name,mimeType,modifiedTime,webViewLink,owners(emailAddress))"},
        items_key="files", limit=limit, capability="drive_read")
    return [normalize(f) for f in items]


def meta(acct: GoogleAccount, file_id: str, capability: str = "drive_read") -> dict:
    return acct.request("drive", "GET", f"/files/{check_id(file_id)}", params={
        "fields": "id,name,mimeType,size,modifiedTime,webViewLink,owners(emailAddress)"}, capability=capability)


def read(acct: GoogleAccount, args: dict) -> dict:
    fid = check_id(args.get("file_id"))
    m = meta(acct, fid)
    mime = m.get("mimeType", "")
    if mime in (DOC_MIME, SHEET_MIME):
        data = acct.request("drive", "GET", f"/files/{fid}/export",
                            params={"mimeType": "text/plain" if mime == DOC_MIME else "text/csv"},
                            capability="drive_read", raw=True)
    elif mime.startswith(TEXT_MIMES):
        if int(m.get("size") or 0) > MAX_READ_BYTES:
            raise ToolInputError("That file is larger than 1 MB; IRIS only reads small text files.")
        data = acct.request("drive", "GET", f"/files/{fid}", params={"alt": "media"}, capability="drive_read", raw=True)
    else:
        raise ToolInputError(f"IRIS can only read Docs, Sheets and plain-text files, not '{mime or 'this type'}'.")
    text = data.decode("utf-8", "replace")
    return {"file": normalize(m), "text": util.cap(text, cfg.MAX_TEXT_CHARS), "truncated": len(text) > cfg.MAX_TEXT_CHARS}


def create_doc(acct: GoogleAccount, args: dict) -> dict:
    title = util.no_control(util.as_text(args, "title", required=True, max_len=300, single_line=True), "title")
    text = util.as_text(args, "text", max_len=100_000)
    doc = acct.request("docs", "POST", "/documents", json_body={"title": title}, capability="docs_write")
    did = doc["documentId"]
    if text:
        acct.request("docs", "POST", f"/documents/{did}:batchUpdate", capability="docs_write", json_body={
            "requests": [{"insertText": {"location": {"index": 1}, "text": text}}]})
    return {"document_id": did, "title": title, "url": f"https://docs.google.com/document/d/{did}/edit"}


def append_doc(acct: GoogleAccount, args: dict) -> dict:
    did = check_id(args.get("document_id"), "document_id")
    text = util.as_text(args, "text", required=True, max_len=100_000)
    acct.request("docs", "POST", f"/documents/{did}:batchUpdate", capability="docs_write", json_body={
        "requests": [{"insertText": {"endOfSegmentLocation": {}, "text": text}}]})
    return {"document_id": did, "appended_chars": len(text), "url": f"https://docs.google.com/document/d/{did}/edit"}


def upload(acct: GoogleAccount, args: dict) -> dict:
    name = util.no_control(util.as_text(args, "name", required=True, max_len=200, single_line=True), "name")
    content = util.as_text(args, "content", required=True, max_len=10 * cfg.MAX_UPLOAD_BYTES)
    raw = content.encode("utf-8")
    if len(raw) > cfg.MAX_UPLOAD_BYTES:
        raise ToolInputError(f"The upload is too large ({len(raw) // 1024} KB; limit {cfg.MAX_UPLOAD_BYTES // 1024} KB).")
    mime = util.as_text(args, "mime_type", max_len=100, single_line=True) or "text/plain"
    if not re.fullmatch(r"text/[a-z0-9.+\-]+|application/json", mime):
        raise ToolInputError("'mime_type' must be a text type (text/plain, text/markdown, text/csv, application/json).")
    boundary = "iris" + secrets.token_hex(12)
    body = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
            + json.dumps({"name": name, "mimeType": mime}) + f"\r\n--{boundary}\r\nContent-Type: {mime}\r\n\r\n").encode() \
        + raw + f"\r\n--{boundary}--".encode()
    f = acct.request("drive_upload", "POST", "/files", params={"uploadType": "multipart", "fields": "id,name,mimeType,webViewLink"},
                     content=body, headers={"Content-Type": f"multipart/related; boundary={boundary}"},
                     capability="drive_write")
    return {"file": normalize(f)}


def share_plan(args: dict) -> tuple[list[str], str]:
    people = util.email_list(args.get("emails"), "emails", max_items=MAX_SHARE)
    if not people:
        raise ToolInputError("'emails' needs at least one person. Sharing with 'anyone with the link' is not supported.")
    role = str(args.get("role") or "reader").strip().lower()
    if role not in ROLES:
        raise ToolInputError(f"'role' must be one of: {', '.join(ROLES)}.")
    return people, role


def share(acct: GoogleAccount, args: dict) -> dict:
    fid = check_id(args.get("file_id"))
    people, role = share_plan(args)
    done = []
    for p in people:
        acct.request("drive", "POST", f"/files/{fid}/permissions", params={"sendNotificationEmail": "true"},
                     json_body={"type": "user", "role": role, "emailAddress": p}, capability="drive_write")
        done.append(p)
    return {"file_id": fid, "shared_with": done, "role": role}


def describe(acct: GoogleAccount, file_id: str, capability: str = "drive_write") -> str:
    try:
        m = meta(acct, file_id, capability)
    except ApiFailure as e:
        raise ToolInputError(f"Could not look up that file to show you ({e}). Nothing was changed.") from e
    return f"File: {util.oneline(m.get('name', '?'))} ({util.oneline(m.get('mimeType', '?'), 80)})"
