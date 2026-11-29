"""In-process fake Microsoft Entra (device code / token) + Microsoft Graph, for tests and the smoke script.

No sockets, no network: ``FakeMicrosoft().transport`` is an ``httpx.MockTransport`` you hand to the connector.
Point the connector's URLs at the fake hosts with ``FakeMicrosoft.env()``.

Failure injection (all deterministic):
  fake.device_mode      "ok" | "slow_down_once" | "expired" | "declined" | "consent_required" | "admin_consent"
                        | "conditional_access" | "public_client_off"
  fake.pending_polls    number of authorization_pending answers before the user "finishes" sign-in
  fake.revoked          refresh -> invalid_grant (AADSTS50173)
  fake.expire_access()  next Graph call gets 401 once (refresh path)
  fake.queue_failures([(429, {"Retry-After": "1"}), (503, {})])   next N Graph calls fail in this order
  fake.granted_scopes   scopes returned by the token endpoint (default: what was requested)
  fake.drop_scope("Mail.Send")   Graph answers 403 for the matching endpoint family
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit

import httpx

LOGIN = "https://login.fake.test"
GRAPH = "https://graph.fake.test/v1.0"
DOWNLOAD_HOST = "https://contoso.sharepoint.com"
CLIENT_ID = "11111111-2222-3333-4444-555555555555"
ME = "student@uni.example"


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.0000000")


def _addr(a: str, name: str = "") -> dict:
    return {"emailAddress": {"address": a, "name": name or a.split("@")[0]}}


class FakeMicrosoft:
    def __init__(self) -> None:
        self.transport = httpx.MockTransport(self._handle)
        # entra
        self.device_mode = "ok"
        self.pending_polls = 1
        self._polls = 0
        self._slowed = False
        self.revoked = False
        self.requested_scopes: list[str] = []
        self.granted_scopes: list[str] | None = None
        self.token_requests: list[dict] = []
        self.devicecode_requests: list[dict] = []
        self._n = 0
        self.access = ""
        self.refresh = ""
        self.refresh_tokens: set[str] = set()
        self.dropped_scopes: set[str] = set()
        self.failures: list[tuple[int, dict]] = []
        # graph
        self.calls: list[tuple[str, str]] = []
        self.sent_mail: list[dict] = []
        self.replies: list[dict] = []
        self.forwards: list[dict] = []
        self.shared: list[dict] = []
        self.responses: list[dict] = []
        self.auth_headers: list[str] = []
        self.version = 0
        self.messages: dict[str, dict] = {}
        self.events: dict[str, dict] = {}
        self.todo: dict[str, dict] = {"L1": {"id": "L1", "displayName": "Tasks", "wellknownListName": "defaultList",
                                              "tasks": {}}}
        self.files: dict[str, dict] = {}
        self._seed()

    # ------------------------------------------------------------------ setup helpers
    @staticmethod
    def env() -> dict:
        return {"IRIS_MS_CLIENT_ID": CLIENT_ID, "IRIS_MS_LOGIN_BASE": LOGIN, "IRIS_MS_GRAPH_BASE": GRAPH,
                "IRIS_MS_AUTHORITY": "organizations"}

    def _id(self, p: str) -> str:
        self._n += 1
        return f"{p}-{self._n}"

    def add_message(self, subject: str, sender: str, body: str, *, folder: str = "inbox", read: bool = False,
                    focused: bool = True, importance: str = "normal", to=(ME,), cc=(), attachments=(),
                    reply_to=None, html: bool = False) -> str:
        self.version += 1
        mid = self._id("AAMk-msg")
        self.messages[mid] = {
            "id": mid, "subject": subject, "from": _addr(sender), "toRecipients": [_addr(a) for a in to],
            "ccRecipients": [_addr(a) for a in cc], "replyTo": [_addr(a) for a in (reply_to or [])],
            "receivedDateTime": _iso(_now() - timedelta(minutes=len(self.messages))), "isRead": read,
            "bodyPreview": body[:255], "body": {"contentType": "html" if html else "text", "content": body},
            "hasAttachments": bool(attachments), "importance": importance, "flag": {"flagStatus": "notFlagged"},
            "inferenceClassification": "focused" if focused else "other", "webLink": f"https://outlook.fake/{mid}",
            "parentFolderId": folder, "_folder": folder, "_v": self.version,
            "attachments": [{"name": n, "size": 10, "contentType": "application/pdf"} for n in attachments]}
        return mid

    def add_event(self, subject: str, start: datetime, minutes: int = 60, *, attendees=(), organizer: str = ME,
                  response: str = "none", etype: str = "singleInstance", location: str = "") -> str:
        self.version += 1
        eid = self._id("AAMk-evt")
        self.events[eid] = {
            "id": eid, "subject": subject, "start": {"dateTime": _iso(start), "timeZone": "UTC"},
            "end": {"dateTime": _iso(start + timedelta(minutes=minutes)), "timeZone": "UTC"}, "isAllDay": False,
            "location": {"displayName": location}, "organizer": _addr(organizer),
            "attendees": [{**_addr(a), "type": "required", "status": {"response": "none"}} for a in attendees],
            "responseStatus": {"response": response}, "isOrganizer": organizer == ME, "isCancelled": False,
            "type": etype, "bodyPreview": "", "showAs": "busy", "_v": self.version}
        return eid

    def add_file(self, path: str, content: str) -> str:
        fid = self._id("01FILE")
        self.files[path] = {"id": fid, "name": path.rsplit("/", 1)[-1], "content": content}
        return fid

    def _seed(self) -> None:
        self.add_message("Welcome", "it@uni.example", "Hello student", read=True)

    def expire_access(self) -> None:
        self.access = ""

    def queue_failures(self, items) -> None:
        self.failures = list(items)

    def drop_scope(self, scope: str) -> None:
        self.dropped_scopes.add(scope)

    @property
    def writes(self) -> list[tuple[str, str]]:
        return [c for c in self.calls if c[0] in ("POST", "PATCH", "PUT", "DELETE")
                and "getSchedule" not in c[1] and "findMeetingTimes" not in c[1]]

    # ------------------------------------------------------------------ http plumbing
    @staticmethod
    def _json(status: int, body=None, headers: dict | None = None) -> httpx.Response:
        return httpx.Response(status, json=body if body is not None else {}, headers=headers or {})

    def _handle(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if f"{url.scheme}://{url.host}" == LOGIN:
            return self._entra(request)
        if f"{url.scheme}://{url.host}" == DOWNLOAD_HOST:
            f = self._file_by_id(url.path.rsplit("/", 1)[-1])
            if request.headers.get("authorization"):
                return self._json(400, {"error": "download URL must not receive the bearer token"})
            return httpx.Response(200, content=(f["content"] if f else "").encode()) if f else self._json(404)
        if f"{url.scheme}://{url.host}" == "https://graph.fake.test":
            return self._graph(request)
        return self._json(599, {"error": "unexpected host " + url.host})

    # ------------------------------------------------------------------ entra
    def _entra(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        path = request.url.path
        if path.endswith("/devicecode"):
            self.devicecode_requests.append(form)
            self.requested_scopes = form.get("scope", "").split()
            bad = {"public_client_off": ("invalid_client", "AADSTS7000218: The request body must contain "
                                                           "client_assertion or client_secret."),
                   "admin_consent": ("invalid_request", "AADSTS90094: admin consent required")}.get(self.device_mode)
            if bad:
                return self._json(400, {"error": bad[0], "error_description": bad[1]})
            return self._json(200, {"device_code": "DEVICECODE-SECRET-xyz", "user_code": "ABCD-1234",
                                    "verification_uri": "https://microsoft.com/devicelogin", "expires_in": 900,
                                    "interval": 1, "message": "To sign in, open the page and enter ABCD-1234"})
        self.token_requests.append(form)
        grant = form.get("grant_type", "")
        if grant.endswith("device_code"):
            return self._device_token(form)
        if grant == "refresh_token":
            if self.revoked or form.get("refresh_token") not in self.refresh_tokens:
                return self._json(400, {"error": "invalid_grant", "error_description":
                                        "AADSTS50173: The provided grant has expired due to it being revoked."})
            return self._issue(form.get("scope", ""))
        return self._json(400, {"error": "unsupported_grant_type"})

    def _device_token(self, form: dict) -> httpx.Response:
        mode = self.device_mode
        if form.get("device_code") != "DEVICECODE-SECRET-xyz":
            return self._json(400, {"error": "bad_verification_code", "error_description": "AADSTS70000"})
        if mode == "expired":
            return self._json(400, {"error": "expired_token", "error_description": "AADSTS70019: code expired"})
        if mode == "slow_down_once" and not self._slowed:
            self._slowed = True
            return self._json(400, {"error": "slow_down", "error_description": "AADSTS70016"})
        self._polls += 1
        if self._polls <= self.pending_polls:
            return self._json(400, {"error": "authorization_pending", "error_description": "AADSTS70016: pending"})
        if mode == "declined":
            return self._json(400, {"error": "authorization_declined", "error_description": "AADSTS70000: declined"})
        if mode == "consent_required":
            return self._json(400, {"error": "consent_required", "error_description": "AADSTS65001: consent"})
        if mode == "admin_consent":
            return self._json(400, {"error": "invalid_grant", "error_description": "AADSTS90094: admin consent"})
        if mode == "conditional_access":
            return self._json(400, {"error": "interaction_required", "error_description": "AADSTS53003: blocked"})
        return self._issue(" ".join(self.requested_scopes))

    def _issue(self, scope: str) -> httpx.Response:
        self._n += 1
        self.access = f"eyJfake.access.token{self._n}"
        self.refresh = f"0.AAAfakeRefreshToken{self._n}"
        self.refresh_tokens.add(self.refresh)
        granted = self.granted_scopes if self.granted_scopes is not None else (scope or " ".join(self.requested_scopes)).split()
        full = " ".join(s if s in ("offline_access", "openid", "profile") else f"https://graph.microsoft.com/{s}"
                        for s in granted)
        return self._json(200, {"token_type": "Bearer", "scope": full, "expires_in": 3599,
                                "access_token": self.access, "refresh_token": self.refresh})

    # ------------------------------------------------------------------ graph
    def _graph(self, request: httpx.Request) -> httpx.Response:
        method = request.method
        raw = unquote(request.url.path)
        path = raw[len("/v1.0"):] if raw.startswith("/v1.0") else raw
        self.calls.append((method, path))
        auth = request.headers.get("authorization", "")
        self.auth_headers.append(auth)
        if not self.access or auth != f"Bearer {self.access}":
            return self._json(401, {"error": {"code": "InvalidAuthenticationToken", "message": "expired"}})
        if self.failures:
            status, headers = self.failures.pop(0)
            return self._json(status, {"error": {"code": "TooManyRequests" if status == 429 else "serviceNotAvailable",
                                                 "message": "slow down"}}, headers)
        q = {k: v[0] for k, v in parse_qs(request.url.query.decode(), keep_blank_values=True).items()}
        body = json.loads(request.content) if request.content and request.headers.get(
            "content-type", "").startswith("application/json") else None
        need = self._need_scope(method, path)
        if need and need in self.dropped_scopes:
            return self._json(403, {"error": {"code": "ErrorAccessDenied",
                                              "message": "Access is denied. Check credentials and try again."}})
        for rx, fn in self._routes():
            m = rx.match(path)
            if m:
                return fn(request, m, q, body)
        return self._json(404, {"error": {"code": "ErrorItemNotFound", "message": f"no route {method} {path}"}})

    @staticmethod
    def _need_scope(method: str, path: str) -> str | None:
        if "/sendMail" in path or path.endswith(("/reply", "/replyAll", "/forward")):
            return "Mail.Send"
        if path.startswith("/me/messages") or path.startswith("/me/mailFolders"):
            return "Mail.ReadWrite" if method != "GET" else "Mail.Read"
        if path.startswith(("/me/events", "/me/calendar", "/me/findMeetingTimes")):
            return "Calendars.ReadWrite" if method != "GET" and "getSchedule" not in path and "findMeeting" not in path else "Calendars.Read"
        if path.startswith("/me/drive"):
            return "Files.ReadWrite" if method in ("PUT", "POST", "PATCH", "DELETE") else "Files.Read"
        return None

    def _routes(self):
        R = re.compile
        return [
            (R(r"^/me$"), lambda r, m, q, b: self._json(200, {"userPrincipalName": ME, "displayName": "Student"})),
            (R(r"^/me/mailFolders/(?P<f>[^/]+)/messages/delta$"), self._mail_delta),
            (R(r"^/me/mailFolders/(?P<f>[^/]+)/messages$"), self._mail_list),
            (R(r"^/me/messages$"), self._mail_root),
            (R(r"^/me/messages/(?P<id>[^/]+)/(?P<act>reply|replyAll|forward|move)$"), self._mail_action),
            (R(r"^/me/messages/(?P<id>[^/]+)$"), self._mail_item),
            (R(r"^/me/sendMail$"), self._send_mail),
            (R(r"^/me/calendarView/delta$"), self._cal_delta),
            (R(r"^/me/calendarView$"), self._cal_view),
            (R(r"^/me/events$"), self._events_root),
            (R(r"^/me/events/(?P<id>[^/]+)/(?P<act>accept|tentativelyAccept|decline|cancel)$"), self._event_action),
            (R(r"^/me/events/(?P<id>[^/]+)$"), self._event_item),
            (R(r"^/me/findMeetingTimes$"), self._find_times),
            (R(r"^/me/calendar/getSchedule$"), self._schedule),
            (R(r"^/me/todo/lists$"), lambda r, m, q, b: self._page(r, q, [
                {k: v for k, v in l.items() if k != "tasks"} for l in self.todo.values()])),
            (R(r"^/me/todo/lists/(?P<l>[^/]+)/tasks$"), self._tasks),
            (R(r"^/me/todo/lists/(?P<l>[^/]+)/tasks/(?P<t>[^/]+)$"), self._task),
            (R(r"^/me/drive/root/children$"), lambda r, m, q, b: self._children(r, q, "")),
            (R(r"^/me/drive/root/search\(q='(?P<q>.*)'\)$"), self._drive_search),
            (R(r"^/me/drive/root:/(?P<p>.+?):/children$"), lambda r, m, q, b: self._children(r, q, m["p"])),
            (R(r"^/me/drive/root:/(?P<p>.+?):/content$"), self._drive_content),
            (R(r"^/me/drive/root:/(?P<p>.+?):$"), self._drive_meta_path),
            (R(r"^/me/drive/items/(?P<id>[^/:]+)/(?P<act>invite|createLink|content)$"), self._drive_item_action),
            (R(r"^/me/drive/root:/(?P<p>.+?):/(?P<act>invite|createLink)$"), self._drive_path_action),
            (R(r"^/me/drive/items/(?P<id>[^/:]+)$"), self._drive_meta_id),
        ]

    # -- paging
    def _page(self, request: httpx.Request, q: dict, items: list, top_default: int = 10) -> httpx.Response:
        top = int(q.get("$top", top_default))
        skip = int(q.get("$skiptoken", 0))
        chunk = items[skip:skip + top]
        out: dict = {"value": chunk}
        if skip + top < len(items):
            nq = {**q, "$skiptoken": str(skip + top)}
            out["@odata.nextLink"] = f"{GRAPH}{unquote(request.url.path)[len('/v1.0'):]}?{urlencode(nq, quote_via=quote)}"
        return self._json(200, out)

    # -- mail
    def _visible(self, m: dict) -> dict:
        return {k: v for k, v in m.items() if not k.startswith("_") and k not in ("body", "attachments")}

    def _mail_list(self, request, m, q, b):
        f = m["f"]
        msgs = [x for x in self.messages.values() if x["_folder"] == f]
        return self._filter_page(request, q, msgs)

    def _mail_root(self, request, m, q, b):
        if request.method == "POST":
            self.version += 1
            mid = self._id("AAMk-msg")
            self.messages[mid] = {**b, "id": mid, "_folder": "drafts", "parentFolderId": "drafts", "isRead": True,
                                  "from": _addr(ME), "bodyPreview": (b.get("body") or {}).get("content", "")[:255],
                                  "receivedDateTime": _iso(_now()), "_v": self.version, "flag": {"flagStatus": "notFlagged"},
                                  "importance": "normal", "inferenceClassification": "focused", "attachments": []}
            return self._json(201, {"id": mid, "webLink": f"https://outlook.fake/{mid}"})
        return self._filter_page(request, q, list(self.messages.values()))

    def _filter_page(self, request, q, msgs):
        flt, search = q.get("$filter", ""), q.get("$search", "").strip('"').lower()
        if "isRead eq false" in flt:
            msgs = [x for x in msgs if not x["isRead"]]
        if "inferenceClassification eq 'focused'" in flt:
            msgs = [x for x in msgs if x["inferenceClassification"] == "focused"]
        mm = re.search(r"from/emailAddress/address eq '([^']+)'", flt)
        if mm:
            msgs = [x for x in msgs if x["from"]["emailAddress"]["address"] == mm.group(1)]
        if search:
            msgs = [x for x in msgs if search in x["subject"].lower() or search in x["body"]["content"].lower()
                    or search in x["from"]["emailAddress"]["address"].lower()]
        msgs = sorted(msgs, key=lambda x: x["receivedDateTime"], reverse=True)
        return self._page(request, q, [self._visible(x) for x in msgs])

    def _mail_item(self, request, m, q, b):
        msg = self.messages.get(m["id"])
        if not msg:
            return self._json(404, {"error": {"code": "ErrorItemNotFound", "message": "missing"}})
        if request.method == "GET":
            return self._json(200, {**self._visible(msg), "body": msg["body"], "attachments": msg["attachments"],
                                    "sentDateTime": msg["receivedDateTime"]})
        if request.method == "PATCH":
            msg.update({k: v for k, v in (b or {}).items()})
            return self._json(200, self._visible(msg))
        if request.method == "DELETE":
            del self.messages[m["id"]]
            return httpx.Response(204)
        return self._json(405)

    def _mail_action(self, request, m, q, b):
        msg = self.messages.get(m["id"])
        if not msg:
            return self._json(404, {"error": {"code": "ErrorItemNotFound", "message": "missing"}})
        act = m["act"]
        if act == "move":
            msg["_folder"] = msg["parentFolderId"] = b["destinationId"]
            return self._json(201, {"id": msg["id"]})
        rec = {"id": msg["id"], **(b or {})}
        if act in ("reply", "replyAll"):
            rec["to"] = [a["emailAddress"]["address"] for a in (msg["replyTo"] or [msg["from"]])]
            if act == "replyAll":
                rec["to"] += [a["emailAddress"]["address"] for a in msg["toRecipients"] + msg["ccRecipients"]]
            rec["all"] = act == "replyAll"
            self.replies.append(rec)
        else:
            self.forwards.append(rec)
        return httpx.Response(202)

    def _send_mail(self, request, m, q, b):
        self.sent_mail.append(b)
        return httpx.Response(202)

    def _mail_delta(self, request, m, q, b):
        if q.get("$deltatoken") == "gone":
            return self._json(410, {"error": {"code": "syncStateNotFound", "message": "gone"}})
        tok = int(q.get("$deltatoken", -1))
        items = [self._visible(x) for x in self.messages.values() if x["_v"] > tok and x["_folder"] == m["f"]]
        return self._json(200, {"value": items, "@odata.deltaLink":
                                f"{GRAPH}/me/mailFolders/{m['f']}/messages/delta?$deltatoken={self.version}"})

    # -- calendar
    def _cal_view(self, request, m, q, b):
        s, e = q["startDateTime"], q["endDateTime"]
        evs = [x for x in self.events.values() if x["start"]["dateTime"][:19] < e[:19] and x["end"]["dateTime"][:19] > s[:19]]
        evs.sort(key=lambda x: x["start"]["dateTime"])
        return self._page(request, q, [{k: v for k, v in x.items() if not k.startswith("_")} for x in evs], 10)

    def _cal_delta(self, request, m, q, b):
        tok = int(q.get("$deltatoken", -1))
        items = [{k: v for k, v in x.items() if not k.startswith("_")} for x in self.events.values() if x["_v"] > tok]
        items += [{"id": i, "@removed": {"reason": "deleted"}} for i, v in self._removed_events if v > tok]
        return self._json(200, {"value": items, "@odata.deltaLink": f"{GRAPH}/me/calendarView/delta?$deltatoken={self.version}"})

    _removed_events: list = []

    def _events_root(self, request, m, q, b):
        self.version += 1
        eid = self._id("AAMk-evt")
        att = b.get("attendees", [])
        self.events[eid] = {"id": eid, "isOrganizer": True, "organizer": _addr(ME), "isCancelled": False,
                            "type": "singleInstance", "responseStatus": {"response": "organizer"}, "bodyPreview": "",
                            "showAs": "busy", "isAllDay": b.get("isAllDay", False), "_v": self.version,
                            **{k: v for k, v in b.items() if k != "attendees"},
                            "attendees": [{**a, "status": {"response": "none"}} for a in att]}
        if att:
            self.shared.append({"invitations": [a["emailAddress"]["address"] for a in att], "event": eid})
        return self._json(201, {"id": eid, "webLink": f"https://outlook.fake/{eid}"})

    def _event_item(self, request, m, q, b):
        ev = self.events.get(m["id"])
        if not ev:
            return self._json(404, {"error": {"code": "ErrorItemNotFound", "message": "missing"}})
        if request.method == "GET":
            return self._json(200, {k: v for k, v in ev.items() if not k.startswith("_")})
        self.version += 1
        if request.method == "PATCH":
            if "attendees" in b:
                b = {**b, "attendees": [{**a, "status": {"response": "none"}} for a in b["attendees"]]}
            ev.update(b)
            ev["_v"] = self.version
            return self._json(200, {k: v for k, v in ev.items() if not k.startswith("_")})
        if request.method == "DELETE":
            self.events.pop(m["id"])
            self._removed_events = [*self._removed_events, (m["id"], self.version)]
            return httpx.Response(204)
        return self._json(405)

    def _event_action(self, request, m, q, b):
        ev = self.events.get(m["id"])
        if not ev:
            return self._json(404, {"error": {"code": "ErrorItemNotFound", "message": "missing"}})
        if m["act"] == "cancel":
            ev["isCancelled"] = True
            self.version += 1
            ev["_v"] = self.version
            self.shared.append({"cancellation": m["id"], "comment": b.get("comment")})
        else:
            self.responses.append({"id": m["id"], "response": m["act"], **(b or {})})
            ev["responseStatus"] = {"response": m["act"]}
        return httpx.Response(202)

    def _find_times(self, request, m, q, b):
        t = b["timeConstraint"]["timeslots"][0]["start"]["dateTime"]
        return self._json(200, {"meetingTimeSuggestions": [{
            "confidence": 100.0, "meetingTimeSlot": {"start": {"dateTime": t, "timeZone": "UTC"},
                                                      "end": {"dateTime": t, "timeZone": "UTC"}},
            "attendeeAvailability": [{"attendee": a, "availability": "free"} for a in b["attendees"]]}]})

    def _schedule(self, request, m, q, b):
        return self._json(200, {"value": [{"scheduleId": s, "availabilityView": "0022", "scheduleItems": [
            {"status": "busy", "start": b["startTime"], "end": b["endTime"], "subject": "SECRET SUBJECT"}]}
            for s in b["schedules"]]})

    # -- to do
    def _tasks(self, request, m, q, b):
        lst = self.todo.get(m["l"])
        if not lst:
            return self._json(404, {"error": {"code": "ErrorItemNotFound", "message": "no list"}})
        if request.method == "POST":
            tid = self._id("TASK")
            lst["tasks"][tid] = {"id": tid, "status": "notStarted", "importance": "normal", **b}
            return self._json(201, lst["tasks"][tid])
        tasks = list(lst["tasks"].values())
        if "status ne 'completed'" in q.get("$filter", ""):
            tasks = [t for t in tasks if t["status"] != "completed"]
        if "status eq 'completed'" in q.get("$filter", ""):
            tasks = [t for t in tasks if t["status"] == "completed"]
        return self._page(request, q, tasks)

    def _task(self, request, m, q, b):
        lst = self.todo.get(m["l"])
        t = lst["tasks"].get(m["t"]) if lst else None
        if not t:
            return self._json(404, {"error": {"code": "ErrorItemNotFound", "message": "no task"}})
        if request.method == "PATCH":
            t.update(b)
        elif request.method == "DELETE":
            del lst["tasks"][m["t"]]
            return httpx.Response(204)
        return self._json(200, t)

    # -- drive
    def _file_by_id(self, fid: str):
        return next((f for f in self.files.values() if f["id"] == fid), None)

    def _file_meta(self, path: str, f: dict) -> dict:
        return {"id": f["id"], "name": f["name"], "size": len(f["content"].encode()), "file": {},
                "webUrl": f"https://contoso-my.sharepoint.com/{quote(path)}", "lastModifiedDateTime": _iso(_now()),
                "parentReference": {"path": "/drive/root:"}}

    def _children(self, request, q, prefix: str):
        pre = prefix.strip("/")
        items = [self._file_meta(p, f) for p, f in sorted(self.files.items())
                 if (p.rsplit("/", 1)[0] if "/" in p else "") == pre]
        return self._page(request, q, items)

    def _drive_search(self, request, m, q, b):
        term = m["q"].replace("''", "'").lower()
        return self._page(request, q, [self._file_meta(p, f) for p, f in self.files.items()
                                       if term in p.lower() or term in f["content"].lower()])

    def _drive_meta_path(self, request, m, q, b):
        f = self.files.get(m["p"])
        if not f:
            return self._json(404, {"error": {"code": "itemNotFound", "message": "missing"}})
        return self._json(200, self._file_meta(m["p"], f))

    def _drive_meta_id(self, request, m, q, b):
        f = self._file_by_id(m["id"])
        if not f:
            return self._json(404, {"error": {"code": "itemNotFound", "message": "missing"}})
        path = next(p for p, x in self.files.items() if x is f)
        return self._json(200, self._file_meta(path, f))

    def _drive_content(self, request, m, q, b):
        p = m["p"]
        if request.method == "PUT":
            exists = p in self.files
            if exists and q.get("@microsoft.graph.conflictBehavior") == "fail":
                return self._json(409, {"error": {"code": "nameAlreadyExists", "message": "exists"}})
            fid = self.files[p]["id"] if exists else self._id("01FILE")
            self.files[p] = {"id": fid, "name": p.rsplit("/", 1)[-1], "content": request.content.decode()}
            return self._json(201, self._file_meta(p, self.files[p]))
        f = self.files.get(p)
        if not f:
            return self._json(404, {"error": {"code": "itemNotFound", "message": "missing"}})
        return httpx.Response(302, headers={"Location": f"{DOWNLOAD_HOST}/dl/{f['id']}"})

    def _drive_path_action(self, request, m, q, b):
        f = self.files.get(m["p"])
        if not f:
            return self._json(404, {"error": {"code": "itemNotFound", "message": "missing"}})
        return self._drive_item_action(request, {"id": f["id"], "act": m["act"]}, q, b)

    def _drive_item_action(self, request, m, q, b):
        f = self._file_by_id(m["id"])
        if not f:
            return self._json(404, {"error": {"code": "itemNotFound", "message": "missing"}})
        if m["act"] == "content":
            return httpx.Response(302, headers={"Location": f"{DOWNLOAD_HOST}/dl/{f['id']}"})
        self.shared.append({"item": m["id"], "act": m["act"], **(b or {})})
        if m["act"] == "createLink":
            return self._json(201, {"link": {"webUrl": f"https://contoso.sharepoint.com/s/{m['id']}"}})
        return self._json(200, {"value": []})
