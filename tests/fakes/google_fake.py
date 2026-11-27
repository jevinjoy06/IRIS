"""A local fake of the Google REST surface IRIS uses: OAuth + Calendar + Tasks + Gmail + Drive + Docs.

Not Google: a deliberately small, strict stand-in so tests and ``scripts/google_connect_smoke.py --fake``
never touch a real account. It enforces what matters for the connector:

* OAuth: PKCE S256 check, redirect_uri match, one-shot codes, refresh-token expiry (testing mode, 7 days),
  revocation, ``invalid_grant`` answers, id_token with an email claim.
* Scopes: every endpoint lists the scopes that may call it; a token without one gets 403.
* Faults: ``fail_next(status, n, retry_after)`` for 429/5xx.
* Everything sent/created is recorded (``sent``, ``drafts``, ``events`` ...) so tests can assert exactly
  what would have left the machine.

Use ``FakeGoogle().transport()`` with ``httpx`` (``GoogleAccount(transport=...)``), or ``serve()`` for a
real localhost HTTP server (the smoke script).
"""
from __future__ import annotations

import base64
import email
import email.policy
import hashlib
import itertools
import json
import re
import threading
from datetime import datetime, timedelta, timezone
from email.utils import formatdate
from typing import Any, Callable
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

A = "https://www.googleapis.com/auth/"


def _b64(d: bytes) -> str:
    return base64.urlsafe_b64encode(d).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class Clock:
    """Shared test clock (epoch seconds). Hand ``clock.now`` to both the fake and the account."""

    def __init__(self, t: float = 1_800_000_000.0):
        self.t = t

    def now(self) -> float:
        return self.t

    __call__ = now

    def advance(self, seconds: float = 0, days: float = 0) -> None:
        self.t += seconds + days * 86400


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, tz=timezone.utc).isoformat().replace("+00:00", "Z")


class FakeGoogle:
    ACCESS_TTL = 3600
    TESTING_REFRESH_TTL = 7 * 86400

    def __init__(self, clock: Clock | None = None, *, client_id: str = "fake-client.apps.googleusercontent.com",
                 client_secret: str = "GOCSPX-fakefakefake", email_addr: str = "me@example.test",
                 refresh_ttl: float | None = TESTING_REFRESH_TTL):
        self.clock = clock or Clock()
        self.client_id, self.client_secret, self.email = client_id, client_secret, email_addr
        self.refresh_ttl = refresh_ttl
        self._ids = itertools.count(1)
        self._lock = threading.RLock()
        # oauth state
        self.codes: dict[str, dict] = {}
        self.refresh_tokens: dict[str, dict] = {}
        self.access_tokens: dict[str, dict] = {}
        self.revoked: set[str] = set()
        # fault injection + request log
        self._faults: list[tuple[int, float | None]] = []
        self.requests: list[dict] = []
        # data
        self.events: dict[str, dict] = {}
        self.tasks: dict[str, dict] = {}
        self.messages: dict[str, dict] = {}
        self.drafts: dict[str, dict] = {}
        self.sent: list[dict] = []
        self.files: dict[str, dict] = {}
        self.docs: dict[str, dict] = {}
        self.permissions: list[dict] = []
        self.labels: dict[str, str] = {"INBOX": "INBOX", "UNREAD": "UNREAD"}

    # ================================================================= test controls
    def nid(self, prefix: str) -> str:
        return f"{prefix}{next(self._ids)}"

    def fail_next(self, status: int, n: int = 1, retry_after: float | None = None) -> None:
        self._faults.extend([(status, retry_after)] * n)

    def revoke_all(self) -> None:
        """User removed the app at myaccount.google.com/permissions."""
        self.revoked.update(self.refresh_tokens)
        self.access_tokens.clear()

    def expire_access_tokens(self) -> None:
        self.access_tokens.clear()

    def calls(self, method: str | None = None, path_contains: str = "") -> list[dict]:
        return [r for r in self.requests if (method is None or r["method"] == method) and path_contains in r["path"]]

    def authorize(self, auth_url: str, *, approve: bool = True, drop_scopes: tuple[str, ...] = (),
                  tamper_state: bool = False) -> str:
        """Play the browser: consent at ``auth_url`` and return the redirect URL it would land on."""
        q = {k: v[0] for k, v in parse_qs(urlparse(auth_url).query).items()}
        redirect = q["redirect_uri"]
        if not approve:
            return f"{redirect}?{urlencode({'error': 'access_denied', 'state': q['state']})}"
        assert q.get("code_challenge_method") == "S256", "PKCE S256 is required"
        scopes = [s for s in q["scope"].split() if s not in drop_scopes]
        code = self.nid("code-")
        self.codes[code] = {"challenge": q["code_challenge"], "redirect": redirect, "scopes": scopes,
                            "client_id": q["client_id"], "offline": q.get("access_type") == "offline"}
        state = "tampered" if tamper_state else q["state"]
        return f"{redirect}?{urlencode({'code': code, 'state': state, 'scope': ' '.join(scopes)})}"

    # ================================================================= seeding helpers
    def add_event(self, summary: str, start: datetime, end: datetime | None = None, *, attendees: list[str] | None = None,
                  organizer: str | None = None, recurrence: list[str] | None = None, status: str = "confirmed",
                  self_response: str = "accepted", location: str | None = None, description: str | None = None,
                  all_day: bool = False) -> dict:
        eid = self.nid("ev")
        end = end or start + timedelta(hours=1)
        ev: dict[str, Any] = {"id": eid, "summary": summary, "status": status, "etag": f'"{eid}-1"',
                              "updated": _iso(self.clock.t), "organizer": {"email": organizer or self.email}}
        if all_day:
            ev["start"], ev["end"] = {"date": start.date().isoformat()}, {"date": end.date().isoformat()}
        else:
            ev["start"] = {"dateTime": start.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")}
            ev["end"] = {"dateTime": end.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")}
        if attendees:
            ev["attendees"] = [{"email": a} for a in attendees] + [
                {"email": self.email, "self": True, "responseStatus": self_response}]
        if recurrence:
            ev["recurrence"] = recurrence
        if location:
            ev["location"] = location
        if description:
            ev["description"] = description
        self.events[eid] = ev
        return ev

    def add_message(self, *, sender: str, subject: str, body: str, to: str | None = None, cc: str | None = None,
                    labels: tuple[str, ...] = ("INBOX", "UNREAD"), date: float | None = None, html: bool = False,
                    thread: str | None = None, reply_to: str | None = None) -> dict:
        mid = self.nid("msg")
        t = date if date is not None else self.clock.t
        headers = [{"name": "From", "value": sender}, {"name": "To", "value": to or self.email},
                   {"name": "Subject", "value": subject}, {"name": "Date", "value": formatdate(t)},
                   {"name": "Message-ID", "value": f"<{mid}@fake.test>"}]
        if cc:
            headers.append({"name": "Cc", "value": cc})
        if reply_to:
            headers.append({"name": "Reply-To", "value": reply_to})
        mime = "text/html" if html else "text/plain"
        msg = {"id": mid, "threadId": thread or self.nid("thr"), "labelIds": list(labels),
               "snippet": re.sub(r"<[^>]+>", "", body)[:200], "internalDate": str(int(t * 1000)),
               "payload": {"mimeType": "multipart/alternative", "headers": headers,
                           "parts": [{"mimeType": mime, "body": {"data": _b64(body.encode())}}]}}
        self.messages[mid] = msg
        return msg

    def add_task(self, title: str, *, notes: str = "", due: str | None = None, status: str = "needsAction") -> dict:
        tid = self.nid("task")
        t = {"id": tid, "title": title, "status": status, "updated": _iso(self.clock.t), "notes": notes}
        if due:
            t["due"] = due
        self.tasks[tid] = t
        return t

    def add_file(self, name: str, content: str = "", mime: str = "text/plain", *, by_app: bool = False,
                 doc_text: str | None = None) -> dict:
        fid = self.nid("file")
        f = {"id": fid, "name": name, "mimeType": mime, "createdTime": _iso(self.clock.t),
             "modifiedTime": _iso(self.clock.t), "_content": content, "_by_app": by_app,
             "webViewLink": f"https://drive.fake/{fid}"}
        if mime == "application/vnd.google-apps.document":
            self.docs[fid] = {"documentId": fid, "title": name, "text": doc_text if doc_text is not None else content}
        self.files[fid] = f
        return f

    # ================================================================= HTTP surface
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        with self._lock:
            url = request.url
            body = request.content
            self.requests.append({"method": request.method, "path": url.path, "query": dict(url.params),
                                  "body": body, "auth": request.headers.get("authorization", "")})
            if self._faults:
                status, ra = self._faults.pop(0)
                hdr = {"Retry-After": str(ra)} if ra is not None else {}
                return self._err(status, "injected fault", headers=hdr)
            try:
                return self._route(request, url.path, dict(url.params), body)
            except _HttpError as e:
                return self._err(e.status, e.message, reason=e.reason)

    def _route(self, req: httpx.Request, path: str, q: dict, body: bytes) -> httpx.Response:
        m = req.method
        if path == "/token":
            return self._token(parse_qs(body.decode()))
        if path == "/revoke":
            tok = parse_qs(body.decode()).get("token", [""])[0]
            if tok in self.refresh_tokens and tok not in self.revoked:
                self.revoked.add(tok)
                self.access_tokens = {k: v for k, v in self.access_tokens.items() if v["refresh"] != tok}
                return httpx.Response(200, json={})
            return httpx.Response(400, json={"error": "invalid_token"})
        if path == "/o/oauth2/v2/auth":           # lets the smoke script / a real browser auto-approve
            redirect = self.authorize(str(req.url))
            return httpx.Response(302, headers={"Location": redirect})
        grant = self._bearer(req)
        j = json.loads(body) if body and "json" in (req.headers.get("content-type") or "") else None
        # --- calendar
        if path.startswith("/calendar/v3/calendars/primary/events"):
            return self._calendar(m, path[len("/calendar/v3/calendars/primary/events"):], q, j, grant)
        # --- tasks
        if path.startswith("/tasks/v1/lists/"):
            return self._tasks(m, path, q, j, grant)
        # --- gmail
        if path.startswith("/gmail/v1/users/me/"):
            return self._gmail(m, path[len("/gmail/v1/users/me/"):], q, j, grant)
        # --- drive
        if path.startswith("/upload/drive/v3/files"):
            self._need(grant, {A + "drive.file", A + "drive"})
            return self._drive_upload(req, body)
        if path.startswith("/drive/v3/"):
            return self._drive(m, path[len("/drive/v3/"):], q, j, grant)
        # --- docs
        if path.startswith("/docs/v1/documents"):
            return self._docs(m, path[len("/docs/v1/documents"):], j, grant)
        return self._err(404, f"no route {m} {path}")

    # ---------------------------------------------------------------- auth
    def _err(self, status: int, message: str, *, reason: str = "", headers: dict | None = None) -> httpx.Response:
        return httpx.Response(status, headers=headers or {}, json={"error": {
            "code": status, "message": message, "errors": [{"reason": reason or "error", "message": message}]}})

    def _token(self, f: dict[str, list[str]]) -> httpx.Response:
        g = lambda k: f.get(k, [""])[0]  # noqa: E731
        if g("client_id") != self.client_id:
            return httpx.Response(401, json={"error": "invalid_client"})
        if self.client_secret and g("client_secret") != self.client_secret:
            return httpx.Response(401, json={"error": "invalid_client"})
        if g("grant_type") == "authorization_code":
            c = self.codes.pop(g("code"), None)
            if not c or c["redirect"] != g("redirect_uri"):
                return httpx.Response(400, json={"error": "invalid_grant", "error_description": "Bad code"})
            if _b64(hashlib.sha256(g("code_verifier").encode()).digest()) != c["challenge"]:
                return httpx.Response(400, json={"error": "invalid_grant", "error_description": "PKCE failed"})
            refresh = "1//0" + _b64(hashlib.sha256(c["challenge"].encode()).digest())[:40]
            self.refresh_tokens[refresh] = {"scopes": c["scopes"], "issued": self.clock.t}
            self.revoked.discard(refresh)
            out = self._mint(refresh)
            out["refresh_token"] = refresh
            return httpx.Response(200, json=out)
        if g("grant_type") == "refresh_token":
            r = g("refresh_token")
            info = self.refresh_tokens.get(r)
            if not info or r in self.revoked:
                return httpx.Response(400, json={"error": "invalid_grant", "error_description": "Token has been expired or revoked."})
            if self.refresh_ttl is not None and self.clock.t - info["issued"] > self.refresh_ttl:
                return httpx.Response(400, json={"error": "invalid_grant", "error_description": "Token has been expired or revoked."})
            return httpx.Response(200, json=self._mint(r))
        return httpx.Response(400, json={"error": "unsupported_grant_type"})

    def _mint(self, refresh: str) -> dict:
        info = self.refresh_tokens[refresh]
        tok = "ya29.fake" + _b64(hashlib.sha256(f"{refresh}{self.clock.t}{next(self._ids)}".encode()).digest())[:30]
        self.access_tokens[tok] = {"refresh": refresh, "expires": self.clock.t + self.ACCESS_TTL, "scopes": set(info["scopes"])}
        payload = _b64(json.dumps({"email": self.email}).encode())
        return {"access_token": tok, "expires_in": self.ACCESS_TTL, "token_type": "Bearer",
                "scope": " ".join(info["scopes"]), "id_token": f"x.{payload}.y"}

    def _bearer(self, req: httpx.Request) -> set[str]:
        h = req.headers.get("authorization", "")
        tok = h[7:] if h.startswith("Bearer ") else ""
        info = self.access_tokens.get(tok)
        if not info or info["expires"] <= self.clock.t or info["refresh"] in self.revoked:
            raise _HttpError(401, "Invalid Credentials", "authError")
        return info["scopes"]

    def _need(self, granted: set[str], accepted: set[str]) -> None:
        if not (granted & accepted):
            raise _HttpError(403, "Request had insufficient authentication scopes.", "insufficientPermissions")

    # ---------------------------------------------------------------- calendar
    def _calendar(self, m: str, rest: str, q: dict, j: Any, grant: set[str]) -> httpx.Response:
        read = {A + "calendar.readonly", A + "calendar.events", A + "calendar"}
        write = {A + "calendar.events", A + "calendar"}
        if m == "GET" and rest in ("", "/"):
            self._need(grant, read)
            lo, hi = q.get("timeMin"), q.get("timeMax")
            items = []
            for ev in self.events.values():
                if ev["status"] == "cancelled" and q.get("showDeleted") != "true":
                    continue
                st = ev["start"].get("dateTime") or ev["start"].get("date") + "T00:00:00Z"
                en = ev["end"].get("dateTime") or ev["end"].get("date") + "T00:00:00Z"
                if lo and en <= lo:
                    continue
                if hi and st >= hi:
                    continue
                if q.get("q") and q["q"].lower() not in json.dumps(ev).lower():
                    continue
                if q.get("updatedMin") and ev["updated"] < q["updatedMin"]:
                    continue
                items.append(ev)
            items.sort(key=lambda e: e["start"].get("dateTime") or e["start"]["date"])
            return self._page(items, q, "items")
        if m == "POST" and rest in ("", "/"):
            self._need(grant, write)
            eid = self.nid("ev")
            ev = {**j, "id": eid, "status": "confirmed", "etag": f'"{eid}-1"', "updated": _iso(self.clock.t),
                  "organizer": {"email": self.email}}
            if ev.get("attendees"):
                ev["attendees"] = [{**a} for a in ev["attendees"]] + [
                    {"email": self.email, "self": True, "responseStatus": "accepted"}]
            self.events[eid] = ev
            self._note_invites(ev, q.get("sendUpdates", "none"), "created")
            return httpx.Response(200, json=ev)
        eid = rest.strip("/")
        ev = self.events.get(eid)
        if ev is None:
            raise _HttpError(404, "Not Found", "notFound")
        if m == "GET":
            self._need(grant, read)
            return httpx.Response(200, json=ev)
        self._need(grant, write)
        if m == "PATCH":
            for k, v in (j or {}).items():
                if k == "attendees":      # PATCH replaces the array; real Google does too
                    ev[k] = v
                else:
                    ev[k] = v
            ev["updated"] = _iso(self.clock.t)
            ev["etag"] = f'"{eid}-{next(self._ids)}"'
            self._note_invites(ev, q.get("sendUpdates", "none"), "updated")
            return httpx.Response(200, json=ev)
        if m == "DELETE":
            self.events.pop(eid)
            self._note_invites(ev, q.get("sendUpdates", "none"), "deleted")
            return httpx.Response(204)
        raise _HttpError(405, "method not allowed")

    def _note_invites(self, ev: dict, send: str, what: str) -> None:
        if send in ("all", "externalOnly") and ev.get("attendees"):
            self.sent.append({"kind": "calendar_" + what, "event": ev["id"],
                              "to": [a["email"] for a in ev["attendees"] if not a.get("self")]})

    # ---------------------------------------------------------------- tasks
    def _tasks(self, m: str, path: str, q: dict, j: Any, grant: set[str]) -> httpx.Response:
        read = {A + "tasks.readonly", A + "tasks"}
        write = {A + "tasks"}
        rest = path.split("/tasks", 2)[2] if path.count("/tasks") > 1 else ""
        rest = rest.strip("/")
        if m == "GET" and not rest:
            self._need(grant, read)
            items = [t for t in self.tasks.values() if q.get("showCompleted") != "false" or t["status"] != "completed"]
            if q.get("showHidden") != "true":
                pass
            return self._page(items, q, "items")
        if m == "POST" and not rest:
            self._need(grant, write)
            t = {**j, "id": self.nid("task"), "status": j.get("status", "needsAction"), "updated": _iso(self.clock.t)}
            self.tasks[t["id"]] = t
            return httpx.Response(200, json=t)
        t = self.tasks.get(rest)
        if t is None:
            raise _HttpError(404, "Not Found", "notFound")
        if m == "GET":
            self._need(grant, read)
            return httpx.Response(200, json=t)
        self._need(grant, write)
        if m == "PATCH":
            t.update(j or {})
            t["updated"] = _iso(self.clock.t)
            return httpx.Response(200, json=t)
        if m == "DELETE":
            self.tasks.pop(rest)
            return httpx.Response(204)
        raise _HttpError(405, "method not allowed")

    # ---------------------------------------------------------------- gmail
    def _gmail(self, m: str, rest: str, q: dict, j: Any, grant: set[str]) -> httpx.Response:
        read = {A + "gmail.readonly", A + "gmail.modify", "https://mail.google.com/"}
        if rest == "messages" and m == "GET":
            self._need(grant, read)
            hits = [x for x in self.messages.values() if self._match(x, q.get("q", ""), q.get("labelIds"))]
            hits.sort(key=lambda x: int(x["internalDate"]), reverse=True)
            out = [{"id": x["id"], "threadId": x["threadId"]} for x in hits]
            return self._page(out, q, "messages", size_key="maxResults")
        mm = re.fullmatch(r"messages/(?!send$)([^/]+)(?:/(modify|trash))?", rest)
        if mm:
            msg = self.messages.get(mm.group(1))
            if msg is None:
                raise _HttpError(404, "Requested entity was not found.", "notFound")
            if mm.group(2) is None and m == "GET":
                self._need(grant, read)
                fmt = q.get("format", "full")
                if fmt == "metadata":
                    slim = {k: v for k, v in msg.items() if k != "payload"}
                    slim["payload"] = {"headers": msg["payload"]["headers"]}
                    return httpx.Response(200, json=slim)
                return httpx.Response(200, json=msg)
            self._need(grant, {A + "gmail.modify"})
            if mm.group(2) == "modify" and m == "POST":
                labels = set(msg["labelIds"]) | set(j.get("addLabelIds", []))
                labels -= set(j.get("removeLabelIds", []))
                msg["labelIds"] = sorted(labels)
                return httpx.Response(200, json=msg)
            if mm.group(2) == "trash" and m == "POST":
                msg["labelIds"] = sorted((set(msg["labelIds"]) - {"INBOX"}) | {"TRASH"})
                return httpx.Response(200, json=msg)
        if rest == "messages/send" and m == "POST":
            self._need(grant, {A + "gmail.send", A + "gmail.compose", A + "gmail.modify"})
            rec = self._parse_raw(j["raw"])
            rec["threadId"] = j.get("threadId")
            rec["id"] = self.nid("sent")
            self.sent.append({"kind": "mail", **rec})
            return httpx.Response(200, json={"id": rec["id"], "threadId": rec["threadId"] or self.nid("thr"),
                                             "labelIds": ["SENT"]})
        if rest == "drafts" and m == "POST":
            self._need(grant, {A + "gmail.compose", A + "gmail.modify"})
            rec = self._parse_raw(j["message"]["raw"])
            rec["id"] = self.nid("draft")
            rec["threadId"] = j["message"].get("threadId")
            self.drafts[rec["id"]] = rec
            return httpx.Response(200, json={"id": rec["id"], "message": {"id": self.nid("msg"), "labelIds": ["DRAFT"]}})
        if rest.startswith("drafts/") and m == "DELETE":
            self._need(grant, {A + "gmail.compose", A + "gmail.modify"})
            if self.drafts.pop(rest.split("/")[1], None) is None:
                raise _HttpError(404, "Requested entity was not found.", "notFound")
            return httpx.Response(204)
        if rest.startswith("labels/") and m == "GET":
            self._need(grant, read)
            unread = sum(1 for x in self.messages.values() if "UNREAD" in x["labelIds"] and "INBOX" in x["labelIds"])
            return httpx.Response(200, json={"id": rest.split("/")[1], "messagesUnread": unread})
        raise _HttpError(404, f"no gmail route {m} {rest}")

    @staticmethod
    def _parse_raw(raw: str) -> dict:
        msg = email.message_from_bytes(_unb64(raw), policy=email.policy.default)
        body = msg.get_body(preferencelist=("plain", "html"))
        return {"to": msg.get("To", ""), "cc": msg.get("Cc", ""), "bcc": msg.get("Bcc", ""), "subject": msg.get("Subject", ""),
                "in_reply_to": msg.get("In-Reply-To", ""), "body": body.get_content() if body else "",
                "headers": {k: str(v) for k, v in msg.items()}}

    @staticmethod
    def _match(msg: dict, query: str, label_ids: str | None) -> bool:
        if label_ids and not set(label_ids.split(",")) <= set(msg["labelIds"]):
            return False
        hdr = {h["name"].lower(): h["value"] for h in msg["payload"]["headers"]}
        text = (hdr.get("subject", "") + " " + msg["snippet"] + " " + hdr.get("from", "")).lower()
        for tok in query.split():
            t = tok.lower()
            if t == "is:unread" and "UNREAD" not in msg["labelIds"]:
                return False
            elif t == "in:inbox" and "INBOX" not in msg["labelIds"]:
                return False
            elif t.startswith("from:") and t[5:] not in hdr.get("from", "").lower():
                return False
            elif t.startswith("label:") and t[6:].upper() not in msg["labelIds"]:
                return False
            elif ":" not in t and t not in text:
                return False
        return True

    # ---------------------------------------------------------------- drive / docs
    def _visible(self, f: dict, grant: set[str]) -> bool:
        if grant & {A + "drive.readonly", A + "drive", "https://www.googleapis.com/auth/drive.metadata.readonly"}:
            return True
        return bool(grant & {A + "drive.file"}) and f["_by_app"]

    @staticmethod
    def _public(f: dict) -> dict:
        return {k: v for k, v in f.items() if not k.startswith("_")}

    def _drive(self, m: str, rest: str, q: dict, j: Any, grant: set[str]) -> httpx.Response:
        any_drive = {A + "drive.readonly", A + "drive", A + "drive.file"}
        if rest == "files" and m == "GET":
            self._need(grant, any_drive)
            term = re.findall(r"contains '((?:[^'\\]|\\.)*)'", q.get("q", ""))
            term = [t.replace("\\'", "'").replace("\\\\", "\\").lower() for t in term]
            items = [self._public(f) for f in self.files.values()
                     if self._visible(f, grant) and all(t in (f["name"] + " " + f["_content"]).lower() for t in term)
                     and "trashed = false" in q.get("q", "trashed = false")]
            return self._page(items, q, "files", size_key="pageSize")
        mm = re.fullmatch(r"files/([^/]+)(/export|/permissions)?", rest)
        if mm:
            f = self.files.get(mm.group(1))
            if f is None or not self._visible(f, grant | ({A + "drive.file"} if m == "POST" else set())):
                raise _HttpError(404, "File not found.", "notFound")
            if mm.group(2) == "/permissions" and m == "POST":
                self._need(grant, {A + "drive.file", A + "drive"})
                perm = {**j, "id": self.nid("perm"), "fileId": f["id"], "notify": q.get("sendNotificationEmail", "true")}
                self.permissions.append(perm)
                if perm["notify"] != "false":
                    self.sent.append({"kind": "drive_share", "to": [perm.get("emailAddress")], "file": f["id"]})
                return httpx.Response(200, json=perm)
            self._need(grant, any_drive)
            if mm.group(2) == "/export":
                if f["mimeType"] != "application/vnd.google-apps.document":
                    raise _HttpError(403, "Export only supports Docs Editors files.", "fileNotExportable")
                return httpx.Response(200, content=self.docs[f["id"]]["text"].encode(), headers={"content-type": "text/plain"})
            if q.get("alt") == "media":
                return httpx.Response(200, content=f["_content"].encode(), headers={"content-type": f["mimeType"]})
            return httpx.Response(200, json=self._public(f) | {"size": str(len(f["_content"]))})
        raise _HttpError(404, f"no drive route {m} {rest}")

    def _drive_upload(self, req: httpx.Request, body: bytes) -> httpx.Response:
        ctype = req.headers.get("content-type", "")
        bm = re.search(r'boundary="?([^";]+)', ctype)
        if not bm:
            raise _HttpError(400, "multipart upload required")
        parts = body.split(b"--" + bm.group(1).encode())
        chunks = [p.strip(b"\r\n") for p in parts if p.strip(b"\r\n") not in (b"", b"--")]
        meta_raw = chunks[0].split(b"\r\n\r\n", 1)[1]
        data = chunks[1].split(b"\r\n\r\n", 1)[1] if len(chunks) > 1 else b""
        meta = json.loads(meta_raw)
        f = self.add_file(meta.get("name", "untitled"), data.decode("utf-8", "replace"),
                          meta.get("mimeType", "text/plain"), by_app=True)
        return httpx.Response(200, json=self._public(f))

    def _docs(self, m: str, rest: str, j: Any, grant: set[str]) -> httpx.Response:
        write = {A + "documents", A + "drive.file", A + "drive"}
        if m == "POST" and rest == "":
            self._need(grant, write)
            f = self.add_file(j.get("title", "Untitled"), "", "application/vnd.google-apps.document", by_app=True, doc_text="")
            return httpx.Response(200, json={"documentId": f["id"], "title": f["name"]})
        mm = re.fullmatch(r"/([^/:]+)(:batchUpdate)?", rest)
        if not mm or mm.group(1) not in self.docs:
            raise _HttpError(404, "Requested entity was not found.", "notFound")
        d = self.docs[mm.group(1)]
        if m == "POST" and mm.group(2):
            self._need(grant, write)
            for r in j.get("requests", []):
                ins = r.get("insertText")
                if ins:
                    d["text"] += ins["text"]
            self.files[d["documentId"]]["_content"] = d["text"]
            return httpx.Response(200, json={"documentId": d["documentId"], "replies": [{}]})
        if m == "GET":
            self._need(grant, write | {A + "documents.readonly"})
            return httpx.Response(200, json={"documentId": d["documentId"], "title": d["title"],
                                             "body": {"content": [{"endIndex": len(d["text"]) + 1}]}})
        raise _HttpError(405, "method not allowed")

    # ---------------------------------------------------------------- paging
    def _page(self, items: list, q: dict, key: str, size_key: str = "maxResults") -> httpx.Response:
        size = int(q.get(size_key, 250))
        start = int(q.get("pageToken") or 0)
        chunk = items[start:start + size]
        out: dict[str, Any] = {key: chunk}
        if start + size < len(items):
            out["nextPageToken"] = str(start + size)
        return httpx.Response(200, json=out)

    # ================================================================= real localhost server
    def serve(self, host: str = "127.0.0.1", port: int = 0):
        """Run the fake as a real HTTP server (used by ``google_connect_smoke.py --fake``).
        Returns (base_url, shutdown)."""
        import http.server

        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            def _do(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                req = httpx.Request(self.command, f"http://{self.headers['Host']}{self.path}",
                                    headers=dict(self.headers), content=body)
                resp = fake.handle(req)
                self.send_response(resp.status_code)
                for k, v in resp.headers.items():
                    if k.lower() not in ("content-length", "transfer-encoding", "content-encoding"):
                        self.send_header(k, v)
                self.send_header("Content-Length", str(len(resp.content)))
                self.end_headers()
                self.wfile.write(resp.content)

            do_GET = do_POST = do_PATCH = do_DELETE = _do  # noqa: N815

            def log_message(self, *a):
                pass

        srv = http.server.ThreadingHTTPServer((host, port), H)
        threading.Thread(target=srv.serve_forever, daemon=True, name="google-fake").start()
        return f"http://{host}:{srv.server_address[1]}", srv.shutdown


class _HttpError(Exception):
    def __init__(self, status: int, message: str, reason: str = ""):
        self.status, self.message, self.reason = status, message, reason
