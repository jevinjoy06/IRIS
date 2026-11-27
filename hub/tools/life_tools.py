"""W6-04 life admin, local: habits, bookmarks, warranties, parts bin, finance CSV, receipts, parcels, recipes, 2FA review.

``habit_log``, ``habit_status``, ``bookmark_save``, ``bookmark_find``, ``warranty_add``, ``warranty_list``,
``parts_bin``, ``budget_from_csv``, ``subscriptions_find``, ``receipt_parse``, ``tracking_numbers``, ``recipe_find``,
``twofa_review``.

* No network at all (egress ``local``): a bookmark is only stored, never fetched; tracking numbers are matched in text
  and a carrier page link is RETURNED for the model to hand to ``open_url`` (which has its own gate). Nothing here
  calls another tool, starts a process or writes a file.
* The writers (``habit_log``, ``bookmark_save``, ``warranty_add``, ``parts_bin``) are ``gated`` in the ``memory``
  domain: free in a plain owner turn, they ask under taint and in autonomous tasks. All rows are owner-scoped
  (``hub/life/store.py``).
* Finance (I-14): ``budget_from_csv``, ``subscriptions_find`` and ``receipt_parse`` return sensitive results. They are
  declared ``transient=True`` AND listed in ``registry.TRANSIENT_TOOLS`` so a turn that used one never goes through
  fact extraction; nothing is sent to any API. Habits, warranties and the 2FA review are treated the same way.
* File readers go through ``file_system._safe_path`` (sandbox root + protected paths), refuse UNC, ``\\\\?\\``, ADS
  and 8.3 spellings, cap the size before parsing (5 MB), sniff the CSV dialect on the first 4 KB only, and cap the
  rows scanned and the rows returned. File text (merchant names, note lines) reaches the model flagged untrusted.
* ``twofa_review`` reads names only: anything that looks like a code, secret or key is dropped.
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import re
import statistics
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

from hub import text_safety
from hub.life import store
from hub.life.store import StoreError
from hub.tools import file_system, policy_decl
from hub.tools.web_fetch import clean_echo, mark_untrusted

MAX_FILE_BYTES = 5 * 1024 * 1024
SNIFF_BYTES = 4096
MAX_SCAN_ROWS = 50_000
MAX_OUT_ROWS = 200
MAX_TEXT_CHARS = 20_000
MAX_URL = 2000

_NOTE = "Local data only: nothing here was sent to any service."
_SENSITIVE_NOTE = ("SENSITIVE personal finance data. Summarise it for the owner only; do not save any of it as a "
                   "memory fact, do not repeat account details, and do not send it anywhere.")

TOOL_DEFINITIONS = [
    {"type": "function", "function": {
        "name": "habit_log",
        "description": ("Record that the user did a habit or routine today (or another day): 'I went to the gym', "
                        "'just did my pushups', 'took my vitamins', 'read for 30 minutes', 'drank 2 glasses of water', "
                        "'I meditated yesterday'. Use it whenever the user reports doing something they might be "
                        "tracking, without asking first. Set undo=true for 'scratch that' / 'I didn't actually do it'. "
                        "Use habit_status to answer how they are doing."),
        "parameters": {"type": "object", "properties": {
            "habit": {"type": "string", "description": "Short habit name, e.g. 'gym', 'meditate', 'water'"},
            "amount": {"type": "number", "description": "How much (minutes, glasses, reps); default 1"},
            "date": {"type": "string", "description": "YYYY-MM-DD if not today (e.g. yesterday)"},
            "note": {"type": "string", "description": "Optional short note"},
            "undo": {"type": "boolean", "description": "Remove the most recent entry of this habit"}},
            "required": ["habit"]}}},
    {"type": "function", "function": {
        "name": "habit_status",
        "description": ("How the user is doing on their habits: current streak, longest streak, days done this month, "
                        "last time. Use for 'how is my gym streak', 'did I work out today', 'how often have I "
                        "meditated', 'show my habits'. One habit or all of them."),
        "parameters": {"type": "object", "properties": {
            "habit": {"type": "string", "description": "Habit name; omit for all habits"},
            "days": {"type": "integer", "description": "Window in days (default 30, max 365)"}},
            "required": []}}},
    {"type": "function", "function": {
        "name": "bookmark_save",
        "description": ("Save a link for later: 'bookmark this', 'save that article', 'remember this page for my "
                        "project', 'add this link to my reading list'. Only stores the address (nothing is "
                        "downloaded). Add a short title and tags when you know them."),
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string", "description": "http(s) address"},
            "title": {"type": "string"}, "tags": {"type": "array", "items": {"type": "string"}},
            "note": {"type": "string", "description": "Why it was saved"}},
            "required": ["url"]}}},
    {"type": "function", "function": {
        "name": "bookmark_find",
        "description": ("Find links the user saved earlier: 'what was that article about FPGAs I saved', 'my saved "
                        "links on baking', 'show my reading list'. Search by words in the title, address, tags or "
                        "note, and/or a tag; with nothing, lists the newest."),
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string"}, "tag": {"type": "string"},
            "limit": {"type": "integer", "description": "Default 10, max 50"}}, "required": []}}},
    {"type": "function", "function": {
        "name": "warranty_add",
        "description": ("Remember a purchase and when its warranty ends: 'I bought a laptop yesterday, 2 year "
                        "warranty', 'the dishwasher warranty runs out in March 2028', 'log my new headphones'. Give "
                        "either warranty_end or warranty_months with the purchase date. Saving the same item again "
                        "updates it. If the user wants a reminder, follow up with alarm_set for a few weeks before "
                        "the end date."),
        "parameters": {"type": "object", "properties": {
            "item": {"type": "string"}, "purchased": {"type": "string", "description": "YYYY-MM-DD"},
            "warranty_months": {"type": "integer", "description": "Length counted from the purchase date"},
            "warranty_end": {"type": "string", "description": "YYYY-MM-DD"},
            "store": {"type": "string"}, "price": {"type": "string"}, "note": {"type": "string"}},
            "required": ["item"]}}},
    {"type": "function", "function": {
        "name": "warranty_list",
        "description": ("List the user's purchases with warranty status and days left: 'what is still under "
                        "warranty', 'which warranties expire soon', 'when does my laptop warranty end'. Use "
                        "expiring_within_days for 'expiring soon'."),
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "Part of an item or store name"},
            "expiring_within_days": {"type": "integer"},
            "include_expired": {"type": "boolean"}}, "required": []}}},
    {"type": "function", "function": {
        "name": "parts_bin",
        "description": ("The user's electronics component inventory (resistors, ICs, boards, cables). action=find to "
                        "look up what they have ('do I have a 10k resistor', 'where are my ESP32s', 'list my "
                        "parts'); action=add to record parts ('I bought 50 10k resistors'); action=use to take "
                        "some out ('I used 3 LM358s'); action=set to correct a count; action=remove to forget a "
                        "part."),
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["find", "add", "use", "set", "remove"]},
            "name": {"type": "string", "description": "Part name or search words, e.g. '10k resistor 0805'"},
            "qty": {"type": "integer"}, "package": {"type": "string"}, "location": {"type": "string"},
            "note": {"type": "string"}}, "required": ["action"]}}},
    {"type": "function", "function": {
        "name": "budget_from_csv",
        "description": ("Where the user's money goes, from a bank or card export (CSV, or OFX/QFX) in their files: "
                        "'how much did I spend on food last month', 'break down my spending', 'what are my biggest "
                        "expenses'. Totals by category, month and merchant. Private: the results are for the owner "
                        "only. Give the file path and optionally a month (YYYY-MM)."),
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "Exported statement (.csv/.ofx/.qfx) in the file sandbox"},
            "month": {"type": "string", "description": "Only this month, YYYY-MM"},
            "top": {"type": "integer", "description": "Merchants to list (default 10, max 50)"}},
            "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "subscriptions_find",
        "description": ("Find recurring charges (subscriptions, memberships, rent-like bills) in a bank or card "
                        "export: 'what subscriptions am I paying for', 'any charges I forgot to cancel', 'how much "
                        "do my subscriptions cost per year'. Reads the same CSV/OFX statement as budget_from_csv. "
                        "Private: for the owner only."),
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "Exported statement (.csv/.ofx/.qfx) in the file sandbox"},
            "min_occurrences": {"type": "integer", "description": "Default 3 (2 for yearly charges)"}},
            "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "receipt_parse",
        "description": ("Pull the merchant, date, total, tax and currency out of receipt text, typically the output "
                        "of ocr_text on a photo of a receipt or a pasted order email: 'what was the total on this "
                        "receipt', 'log this receipt', 'when did I buy this'. Pass the text; to scan a photo, run "
                        "ocr_text first."),
        "parameters": {"type": "object", "properties": {
            "text": {"type": "string", "description": "Receipt text (max 20000 characters)"}},
            "required": ["text"]}}},
    {"type": "function", "function": {
        "name": "tracking_numbers",
        "description": ("Find parcel tracking numbers (UPS, USPS, FedEx, DHL, Amazon) in text such as an email or "
                        "message and give the carrier's tracking page for each: 'where is my package', 'what is the "
                        "tracking number in this email', 'track my order'. Nothing is fetched; to show the page, "
                        "pass the returned url to open_url."),
        "parameters": {"type": "object", "properties": {
            "text": {"type": "string", "description": "Text containing tracking numbers (max 20000 characters)"}},
            "required": ["text"]}}},
    {"type": "function", "function": {
        "name": "recipe_find",
        "description": ("Find recipes in the user's notes vault by ingredient or dish: 'what can I cook with "
                        "chicken and rice', 'find my lasagna recipe', 'dinner ideas from my notes'. Ranks notes by "
                        "how many of the ingredients they use and lists what is missing."),
        "parameters": {"type": "object", "properties": {
            "ingredients": {"type": "array", "items": {"type": "string"}, "description": "What they have"},
            "query": {"type": "string", "description": "Dish name or words in the recipe"},
            "limit": {"type": "integer", "description": "Default 5, max 15"}}, "required": []}}},
    {"type": "function", "function": {
        "name": "twofa_review",
        "description": ("Review the user's own note of which accounts still lack two-factor authentication: 'which "
                        "of my accounts don't have 2FA', 'security checklist', 'what should I turn 2FA on for'. "
                        "Reads a note in the notes vault (default names: 2FA, Security/2FA); returns account names "
                        "only, never codes or secrets."),
        "parameters": {"type": "object", "properties": {
            "note": {"type": "string", "description": "Vault-relative note path if not the default"}},
            "required": []}}},
]
LIFE_TOOL_NAMES = frozenset(d["function"]["name"] for d in TOOL_DEFINITIONS)
# Results that must never reach fact extraction or personal-model learning (I-14). The registry reads this.
SENSITIVE_TOOL_NAMES = LIFE_TOOL_NAMES

_WRITERS = ("habit_log", "bookmark_save", "warranty_add", "parts_bin")
for _n in sorted(LIFE_TOOL_NAMES):
    if _n in _WRITERS:
        policy_decl.declare(_n, policy_decl.ToolPolicy(
            policy="gated", egress="local", domain="memory", runs_on="hub machine (its own life-admin tables)",
            transient=True))
    else:
        policy_decl.declare(_n, policy_decl.ToolPolicy(
            policy="read_only", egress="local", domain="observe",
            runs_on="hub machine (own tables, the file sandbox or the notes vault)",
            result_taint="file" if _n in ("budget_from_csv", "subscriptions_find", "receipt_parse", "recipe_find",
                                          "twofa_review", "bookmark_find", "warranty_list") else "-",
            transient=True))


# ---------------------------------------------------------------------------------------------- argument helpers
def _int(v: object, default: int, lo: int, hi: int, what: str) -> int:
    if v in (None, ""):
        return default
    if isinstance(v, bool) or not isinstance(v, (int, float)) or (isinstance(v, float) and not v.is_integer()):
        raise StoreError(f"{what} must be a whole number")
    return max(lo, min(int(v), hi))


def _str_list(v: object, n: int, each: int) -> list[str]:
    if isinstance(v, str):
        v = re.split(r"[,;]", v)
    if not isinstance(v, list):
        return []
    out = []
    for x in v[:n]:
        s = store.text(x, each)
        if s and s.lower() not in [o.lower() for o in out]:
            out.append(s)
    return out


def _fenced(res: dict, source: str = "file") -> dict:
    return mark_untrusted(res, source=source)


# ---------------------------------------------------------------------------------------------- habits
def habit_log(a: dict) -> dict:
    habit = store.text(a.get("habit"), 60, "habit", required=True)
    if a.get("undo") is True:
        gone = store.habit_undo(habit)
        return ({"ok": True, "removed": gone} if gone else {"ok": False, "error": f"no '{habit}' entries to remove"})
    amount = a.get("amount", 1)
    if isinstance(amount, bool) or not isinstance(amount, (int, float)) or amount != amount:
        raise StoreError("amount must be a number")
    day = store.parse_day(a["date"]) if a.get("date") not in (None, "") else None
    done = store.habit_log(habit, day, float(amount), a.get("note") or "")
    st = store.habit_status(habit)
    return {"ok": True, "logged": done, "status": st[0] if st else None}


def habit_status(a: dict) -> dict:
    rows = store.habit_status(a.get("habit") or None, _int(a.get("days"), 30, 1, 365, "days"))
    if not rows:
        return {"ok": True, "habits": [], "note": "no habits logged yet" if not a.get("habit")
                else f"nothing logged for '{store.text(a.get('habit'), 60)}' yet"}
    return {"ok": True, "habits": rows}


# ---------------------------------------------------------------------------------------------- bookmarks
def _clean_url(raw: object) -> str:
    s = store.text(raw, MAX_URL + 1, "url", required=True)
    if len(s) > MAX_URL:
        raise StoreError("that address is too long")
    try:
        u = urlsplit(s)
        host = u.hostname
    except ValueError:
        raise StoreError("not a valid address") from None
    if u.scheme.lower() not in ("http", "https") or not host:
        raise StoreError("only http(s) addresses can be bookmarked")
    if u.username or u.password:
        raise StoreError("addresses with a user name or password are not saved")
    return s


def bookmark_save(a: dict) -> dict:
    url = _clean_url(a.get("url"))
    res = store.bookmark_save(url, store.text(a.get("title"), 200), _str_list(a.get("tags"), 8, 30),
                              store.text(a.get("note"), 300))
    return {"ok": True, **res}


def bookmark_find(a: dict) -> dict:
    hits, total = store.bookmark_find(store.text(a.get("query"), 100), store.text(a.get("tag"), 30),
                                      _int(a.get("limit"), 10, 1, 50, "limit"))
    return _fenced({"ok": True, "bookmarks": hits, "total": total, "truncated": total > len(hits)})


# ---------------------------------------------------------------------------------------------- warranties
def warranty_add(a: dict) -> dict:
    item = store.text(a.get("item"), 100, "item", required=True)
    purchased = store.parse_day(a["purchased"], "purchased") if a.get("purchased") not in (None, "") else None
    end = store.parse_day(a["warranty_end"], "warranty_end") if a.get("warranty_end") not in (None, "") else None
    if end is None and a.get("warranty_months") not in (None, ""):
        months = _int(a.get("warranty_months"), 0, 1, 600, "warranty_months")
        if purchased is None:
            raise StoreError("warranty_months needs the purchase date (purchased)")
        end = store.add_months(purchased, months)
    if purchased and end and end < purchased:
        raise StoreError("the warranty cannot end before the purchase")
    res = store.warranty_add(item, purchased, end, store.text(a.get("store"), 80), store.text(a.get("price"), 30),
                             store.text(a.get("note"), 200))
    if end:
        res["remind_on"] = (end - timedelta(days=30)).isoformat()
    return {"ok": True, **res}


def warranty_list(a: dict) -> dict:
    within = a.get("expiring_within_days")
    rows = store.warranty_list(store.text(a.get("query"), 80),
                               _int(within, 0, 0, 3650, "expiring_within_days") if within not in (None, "") else None,
                               a.get("include_expired") is True)
    return _fenced({"ok": True, "warranties": rows[:MAX_OUT_ROWS], "total": len(rows)})


# ---------------------------------------------------------------------------------------------- parts bin
def parts_bin(a: dict) -> dict:
    action = a.get("action")
    name = store.text(a.get("name"), 100)
    if action == "find":
        hits, total = store.parts_find(name)
        return _fenced({"ok": True, "parts": hits, "total": total, "truncated": total > len(hits)})
    if action not in ("add", "use", "set", "remove"):
        raise StoreError("action must be find, add, use, set or remove")
    if not name:
        raise StoreError("name is required")
    if action == "remove":
        return ({"ok": True, "removed": name} if store.parts_remove(name)
                else {"ok": False, "error": f"{name} is not in the parts bin"})
    if action == "set" and a.get("qty") in (None, ""):
        raise StoreError("set needs qty")
    qty = _int(a.get("qty"), 1, 0 if action == "set" else 1, 10_000_000, "qty")
    pkg = store.text(a["package"], 40) if "package" in a and a["package"] is not None else None
    loc = store.text(a["location"], 60) if "location" in a and a["location"] is not None else None
    note = store.text(a["note"], 200) if "note" in a and a["note"] is not None else None
    if action == "add":
        known = store.parts_find(name, 100)[0]
        exact = [p for p in known if store.key(p["name"]) == (store.key(name) or name.lower())]
        res = store.parts_change(name, None if exact else qty, qty if exact else None, pkg, loc, note)
    elif action == "use":
        res = store.parts_change(name, None, -qty, pkg, loc, note)
    else:
        res = store.parts_change(name, qty, None, pkg, loc, note)
    return {"ok": True, **res}


# ---------------------------------------------------------------------------------------------- statement reading
_DATE_NAMES = ("date", "posted", "posting date", "transaction date", "trans date", "booking date", "datum")
_DESC_NAMES = ("description", "memo", "name", "payee", "merchant", "details", "narrative", "transaction", "reference")
_AMT_NAMES = ("amount", "amt", "value", "transaction amount")
_DEBIT_NAMES = ("debit", "withdrawal", "withdrawals", "money out", "paid out", "debits")
_CREDIT_NAMES = ("credit", "deposit", "deposits", "money in", "paid in", "credits")
_CAT_NAMES = ("category", "type", "categories")

CATEGORIES = (
    ("income", ("payroll", "direct dep", "salary", "paycheck", "interest paid", "refund", "reimburse")),
    ("transfer", ("transfer", "zelle", "venmo", "paypal", "cash app", "payment thank", "autopay", "credit card pay")),
    ("rent and housing", ("rent", "mortgage", "hoa", "property tax", "apartment", "landlord")),
    ("utilities", ("electric", "water util", "gas bill", "internet", "comcast", "xfinity", "spectrum", "verizon",
                   "at&t", "t-mobile", "utility", "phone bill")),
    ("groceries", ("grocery", "heb", "h-e-b", "kroger", "walmart", "aldi", "costco", "trader joe", "whole foods",
                   "safeway", "publix", "target")),
    ("dining", ("restaurant", "cafe", "coffee", "starbucks", "mcdonald", "chipotle", "pizza", "doordash", "uber eats",
                "grubhub", "taco", "burger", "bar ", "diner", "bakery")),
    ("transport", ("uber", "lyft", "shell", "exxon", "chevron", "fuel", "gas station", "parking", "metro", "transit",
                   "toll", "airlines", "amtrak")),
    ("subscriptions", ("netflix", "spotify", "hulu", "disney", "youtube", "apple.com", "icloud", "google storage",
                       "subscription", "membership", "prime", "patreon", "github", "openai", "adobe")),
    ("health", ("pharmacy", "cvs", "walgreens", "clinic", "dental", "doctor", "medical", "hospital", "gym", "fitness")),
    ("shopping", ("amazon", "amzn", "ebay", "etsy", "best buy", "ikea", "home depot", "lowes", "bookstore", "digikey",
                  "mouser", "adafruit", "sparkfun")),
    ("entertainment", ("cinema", "theater", "steam", "playstation", "xbox", "nintendo", "ticket", "concert")),
    ("education", ("tuition", "university", "textbook", "chegg", "coursera", "udemy")),
)


class StatementError(ValueError):
    """Unreadable or unsuitable statement; the message is shown to the model."""


def _safe_statement_path(raw: object) -> "file_system.Path":
    if not isinstance(raw, str) or not raw.strip():
        raise StatementError("path is required")
    p = raw.strip()
    if len(p) > 300 or p.startswith(("\\\\", "//")) or re.search(r"[\x00-\x1f<>\"|?*]", p) \
            or re.match(r"^[A-Za-z]:(?![\\/])", p) or ":" in re.sub(r"^[A-Za-z]:", "", p) or re.search(r"~\d", p):
        raise StatementError("that path is not allowed")
    try:
        fp = file_system._safe_path(p)
    except PermissionError as e:
        raise StatementError(str(e)[:160]) from None
    if not fp.is_file():
        raise StatementError("file not found")
    if fp.suffix.lower() not in (".csv", ".txt", ".ofx", ".qfx", ".tsv"):
        raise StatementError("expected a .csv, .tsv, .ofx or .qfx statement")
    if fp.stat().st_size > MAX_FILE_BYTES:
        raise StatementError(f"file is over {MAX_FILE_BYTES // (1024 * 1024)} MB")
    return fp


def _read_text(fp) -> str:
    with open(fp, "rb") as fh:  # bounded read (SA-W6-A L3)
        raw = fh.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise StatementError("file is too large")
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1")


def _money(s: object) -> Decimal | None:
    t = str(s or "").strip()
    if not t:
        return None
    neg = (t.startswith("(") and t.endswith(")")) or t.startswith("-") or t.endswith("-") or t.upper().endswith("DR")
    t = re.sub(r"(?i)\b(cr|dr)\b", "", t)
    t = re.sub(r"[^\d.,]", "", t)
    if not t or not re.search(r"\d", t):
        return None
    if "." in t and "," in t:
        dec = "." if t.rfind(".") > t.rfind(",") else ","
        t = t.replace("," if dec == "." else ".", "").replace(dec, ".")
    elif "," in t:
        t = t.replace(",", ".") if re.search(r",\d{1,2}$", t) and t.count(",") == 1 else t.replace(",", "")
    if t.count(".") > 1:
        return None
    try:
        v = Decimal(t)
    except InvalidOperation:
        return None
    return -v if neg else v


_MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov",
                                       "dec"), 1)}


def _date(s: object) -> date | None:
    t = str(s or "").strip()[:40]
    try:
        m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", t) or re.match(r"^(\d{4})(\d{2})(\d{2})", t)
        if m:
            return date(int(m[1]), int(m[2]), int(m[3]))
        m = re.match(r"^(\d{1,2})[/.-](\d{1,2})[/.-](\d{2,4})", t)
        if m:
            a, b, y = int(m[1]), int(m[2]), int(m[3])
            y = y + 2000 if y < 100 else y
            return date(y, b, a) if a > 12 else date(y, a, b)
        m = re.match(r"^([A-Za-z]{3})[a-z]*\.? (\d{1,2}),? (\d{4})", t)
        if m and m[1].lower() in _MONTHS:
            return date(int(m[3]), _MONTHS[m[1].lower()], int(m[2]))
        m = re.match(r"^(\d{1,2}) ([A-Za-z]{3})[a-z]* (\d{4})", t)
        if m and m[2].lower() in _MONTHS:
            return date(int(m[3]), _MONTHS[m[2].lower()], int(m[1]))
    except ValueError:
        return None
    return None


def _find_col(header: list[str], names: tuple[str, ...]) -> int | None:
    low = [h.strip().lower() for h in header]
    for n in names:
        if n in low:
            return low.index(n)
    for n in names:
        for i, h in enumerate(low):
            if n in h:
                return i
    return None


def _parse_ofx(text: str) -> list[dict]:
    if re.search(r"<!DOCTYPE|<!ENTITY", text, re.IGNORECASE):
        raise StatementError("that OFX file is not accepted")
    out = []
    for blk in re.findall(r"<STMTTRN>(.*?)(?:</STMTTRN>|(?=<STMTTRN>)|$)", text, re.DOTALL | re.IGNORECASE)[:MAX_SCAN_ROWS]:
        def tag(n: str) -> str:
            m = re.search(rf"<{n}>\s*([^<\r\n]*)", blk, re.IGNORECASE)
            return m.group(1).strip() if m else ""
        amt, d = _money(tag("TRNAMT")), _date(tag("DTPOSTED"))
        if amt is None or d is None:
            continue
        out.append({"date": d, "amount": amt, "desc": tag("NAME") or tag("MEMO"), "cat": ""})
    return out


def _sniff_delimiter(head: str) -> str:
    """Capped sniff over the first 4 KB: the delimiter whose per-line count is most consistent (preamble lines tolerated)."""
    lines = [ln for ln in head.splitlines()[:30] if ln.strip()]
    best, best_score = ",", 0
    for d in (",", ";", "	", "|"):
        counts = [ln.count(d) for ln in lines]
        modal = max(set(counts), key=counts.count) if counts else 0
        score = modal * counts.count(modal) if modal else 0
        if score > best_score:
            best, best_score = d, score
    return best


def _parse_csv(text: str) -> tuple[list[dict], list[str]]:
    notes: list[str] = []
    delim = _sniff_delimiter(text[:SNIFF_BYTES])
    rows: list[list[str]] = []
    truncated = False
    try:
        for i, r in enumerate(csv.reader(io.StringIO(text), delimiter=delim)):
            if i >= MAX_SCAN_ROWS + 16:
                truncated = True
                break
            rows.append(r)
    except csv.Error as e:
        raise StatementError(f"not a readable CSV ({str(e)[:60]})") from None
    hidx = None
    for i, r in enumerate(rows[:15]):
        lows = [c.strip().lower() for c in r]
        if len(r) >= 2 and any(c in _DATE_NAMES or "date" in c for c in lows) \
                and any(any(n in c for n in _AMT_NAMES + _DEBIT_NAMES + _CREDIT_NAMES) for c in lows):
            hidx = i
            break
    if hidx is None:
        raise StatementError("could not find a header row with a date and an amount column")
    if truncated or len(rows) > hidx + 1 + MAX_SCAN_ROWS:
        rows = rows[:hidx + 1 + MAX_SCAN_ROWS]
        notes.append(f"only the first {MAX_SCAN_ROWS} rows were read")
    header = rows[hidx]
    di, si = _find_col(header, _DATE_NAMES), _find_col(header, _DESC_NAMES)
    ai, dbi, cri = _find_col(header, _AMT_NAMES), _find_col(header, _DEBIT_NAMES), _find_col(header, _CREDIT_NAMES)
    ci = _find_col(header, _CAT_NAMES)
    if di is None or (ai is None and dbi is None and cri is None):
        raise StatementError("could not identify the date and amount columns")
    out, skipped = [], 0
    for r in rows[hidx + 1:]:
        def cell(i):
            return r[i] if i is not None and i < len(r) else ""
        d = _date(cell(di))
        if ai is not None and _money(cell(ai)) is not None:
            amt = _money(cell(ai))
        else:
            debit, credit = _money(cell(dbi)), _money(cell(cri))
            amt = None if debit is None and credit is None else abs(credit or Decimal(0)) - abs(debit or Decimal(0))
        if d is None or amt is None:
            skipped += 1
            continue
        out.append({"date": d, "amount": amt, "desc": cell(si), "cat": cell(ci).strip()[:40]
                    if ci is not None and ci != si else ""})
    if skipped:
        notes.append(f"{skipped} row(s) skipped (no readable date or amount)")
    return out, notes


def load_statement(raw_path: object) -> tuple[list[dict], list[str]]:
    fp = _safe_statement_path(raw_path)
    text = _read_text(fp)
    if fp.suffix.lower() in (".ofx", ".qfx") or re.match(r"\s*(OFXHEADER|<\?xml|<OFX)", text[:200], re.IGNORECASE):
        txns, notes = _parse_ofx(text), []
    else:
        txns, notes = _parse_csv(text)
    if not txns:
        raise StatementError("no transactions found in that file")
    # Sign convention: negative = money out. A statement with no negative amounts lists charges as positive numbers.
    if not any(t["amount"] < 0 for t in txns):
        for t in txns:
            t["amount"] = -t["amount"]
        notes.append("all amounts were positive, so they were treated as spending (card statement style)")
    return txns, notes


def _merchant(desc: str) -> str:
    s = text_safety.strip(desc).lower()
    s = re.sub(r"\b(pos|purchase|debit card|debit|card|recurring|payment|ach|web id|pmt|checkcard|visa|mc)\b", " ", s)
    s = re.sub(r"[#*]\s*\w*|\d+|[^a-z&' .-]", " ", s)
    toks = [t for t in re.split(r"\s+", s) if len(t) > 1][:3]
    return " ".join(toks)[:40] or "unknown"


def _category(t: dict) -> str:
    if t["cat"]:
        return clean_echo(t["cat"], 30).lower()
    d = t["desc"].lower()
    if t["amount"] > 0:
        return "income" if not any(w in d for w in ("transfer", "refund")) else "transfer"
    for name, words in CATEGORIES:
        if any(w in d for w in words):
            return name
    return "other"


def _f(d: Decimal) -> float:
    return float(round(d, 2))


def budget_from_csv(a: dict) -> dict:
    try:
        txns, notes = load_statement(a.get("path"))
    except StatementError as e:
        return {"ok": False, "error": str(e)}
    month = a.get("month")
    if month not in (None, ""):
        if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", str(month)):
            raise StoreError("month must be YYYY-MM")
        txns = [t for t in txns if t["date"].isoformat()[:7] == month]
        if not txns:
            return {"ok": False, "error": f"no transactions in {month}"}
    top = _int(a.get("top"), 10, 1, 50, "top")
    spend: dict[str, Decimal] = defaultdict(Decimal)
    counts: dict[str, int] = defaultdict(int)
    months: dict[str, list[Decimal]] = defaultdict(lambda: [Decimal(0), Decimal(0)])
    merchants: dict[str, Decimal] = defaultdict(Decimal)
    income = total_spend = Decimal(0)
    for t in txns:
        cat = _category(t)
        m = t["date"].isoformat()[:7]
        if t["amount"] > 0:
            if cat == "transfer":
                continue
            income += t["amount"]
            months[m][1] += t["amount"]
            continue
        if cat == "transfer":
            continue
        v = -t["amount"]
        total_spend += v
        spend[cat] += v
        counts[cat] += 1
        months[m][0] += v
        merchants[_merchant(t["desc"])] += v
    cats = [{"category": c, "spent": _f(v), "share_pct": round(float(v / total_spend * 100), 1) if total_spend else 0,
             "transactions": counts[c]} for c, v in sorted(spend.items(), key=lambda kv: -kv[1])][:MAX_OUT_ROWS]
    res = {"ok": True, "sensitive": True, "handling": _SENSITIVE_NOTE, "note": _NOTE,
           "period": {"from": min(t["date"] for t in txns).isoformat(), "to": max(t["date"] for t in txns).isoformat()},
           "transactions": len(txns), "spent": _f(total_spend), "income": _f(income), "net": _f(income - total_spend),
           "by_category": cats,
           "by_month": [{"month": m, "spent": _f(v[0]), "income": _f(v[1])} for m, v in sorted(months.items())][:MAX_OUT_ROWS],
           "top_merchants": [{"merchant": clean_echo(k, 40), "spent": _f(v)}
                             for k, v in sorted(merchants.items(), key=lambda kv: -kv[1])[:top]],
           "assumptions": notes + ["transfers and card payments are left out of spending and income",
                                   "categories come from the file's own category column or keyword guesses"]}
    return _fenced(res)


# ---------------------------------------------------------------------------------------------- subscriptions
_CADENCE = (("weekly", 5, 9, 7), ("monthly", 26, 35, 30.4), ("quarterly", 84, 98, 91), ("yearly", 350, 380, 365))


def subscriptions_find(a: dict) -> dict:
    try:
        txns, notes = load_statement(a.get("path"))
    except StatementError as e:
        return {"ok": False, "error": str(e)}
    min_n = _int(a.get("min_occurrences"), 3, 2, 12, "min_occurrences")
    groups: dict[str, list[dict]] = defaultdict(list)
    for t in txns:
        if t["amount"] < 0 and _category(t) != "transfer":
            groups[_merchant(t["desc"])].append(t)
    found = []
    for name, items in groups.items():
        items.sort(key=lambda t: t["date"])
        days = sorted({t["date"] for t in items})
        gaps = [(b - a_).days for a_, b in zip(days, days[1:])]
        if not gaps:
            continue
        for label, lo, hi, per_year_days in _CADENCE:
            ok_gaps = [g for g in gaps if lo <= g <= hi]
            need = 2 if label == "yearly" else min_n
            if len(days) < need or len(ok_gaps) < max(1, int(len(gaps) * 0.7 + 0.999)):
                continue
            amts = [-t["amount"] for t in items]
            med = Decimal(str(statistics.median([float(x) for x in amts])))
            if med <= 0 or sum(1 for x in amts if abs(x - med) <= med * Decimal("0.25")) < len(amts) * 0.7:
                continue
            per_year = Decimal(str(365 / per_year_days))
            last = days[-1]
            found.append({"merchant": clean_echo(name, 40), "cadence": label, "typical_charge": _f(med),
                          "charges_seen": len(items), "last_charge": last.isoformat(),
                          "next_expected": (last + timedelta(days=round(per_year_days))).isoformat(),
                          "yearly_cost": _f(med * per_year)})
            break
    found.sort(key=lambda r: -r["yearly_cost"])
    total_year = sum(r["yearly_cost"] for r in found)
    return _fenced({"ok": True, "sensitive": True, "handling": _SENSITIVE_NOTE, "note": _NOTE,
                    "subscriptions": found[:MAX_OUT_ROWS], "count": len(found),
                    "estimated_yearly_total": round(total_year, 2),
                    "estimated_monthly_total": round(total_year / 12, 2),
                    "assumptions": notes + ["a charge counts as recurring when it repeats at a steady interval "
                                            "with a similar amount; check each one before cancelling"]})


# ---------------------------------------------------------------------------------------------- receipts
_AMT = r"([\$€£]?\s?\d{1,3}(?:[,.]\d{3})*[.,]\d{2}|[\$€£]\s?\d+)"
_TOTAL_RE = re.compile(r"(?im)^\s*(?:grand\s+total|total\s+due|amount\s+due|balance\s+due|order\s+total|total|"
                       r"amount\s+paid|total\s+amount)\b[^\d\n$€£-]{0,25}" + _AMT)
_SUB_RE = re.compile(r"(?im)^\s*sub\s*-?\s*total\b[^\d\n$€£]{0,25}" + _AMT)
_TAX_RE = re.compile(r"(?im)^\s*(?:sales\s+)?(?:tax|vat|gst|hst)\b[^\d\n$€£]{0,25}" + _AMT)
_CURR = {"$": "USD", "€": "EUR", "£": "GBP"}


def _receipt_date(t: str) -> date | None:
    for m in re.finditer(r"\b(\d{4}-\d{2}-\d{2}|\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}|"
                         r"[A-Za-z]{3,9}\.? \d{1,2},? \d{4}|\d{1,2} [A-Za-z]{3,9}\.? \d{4})\b", t):
        d = _date(m.group(1))
        if d and 2000 <= d.year <= store.today().year + 1:
            return d
    return None


def receipt_parse(a: dict) -> dict:
    raw = a.get("text")
    if not isinstance(raw, str) or not raw.strip():
        raise StoreError("text is required (run ocr_text on the photo first)")
    t = text_safety.strip(raw)[:MAX_TEXT_CHARS]
    lines = [ln.strip() for ln in t.splitlines() if ln.strip()]
    merchant = ""
    for ln in lines[:8]:
        if re.search(r"[A-Za-z]{3}", ln) and not re.search(r"\d{3,}|receipt|invoice|order|www\.|@|welcome|thank", ln, re.I):
            merchant = clean_echo(ln, 60)
            break
    totals = [_money(m.group(1)) for m in _TOTAL_RE.finditer(t)]
    totals = [x for x in totals if x is not None]
    total = totals[-1] if totals else None
    guess = False
    if total is None:
        amts = [_money(m) for m in re.findall(_AMT, t)]
        amts = [x for x in amts if x is not None and x > 0]
        if amts:
            total, guess = max(amts), True
    tax = next((x for x in (_money(m.group(1)) for m in _TAX_RE.finditer(t)) if x is not None), None)
    sub = next((x for x in (_money(m.group(1)) for m in _SUB_RE.finditer(t)) if x is not None), None)
    sym = next((c for c in "$€£" if c in t), "")
    cur = _CURR.get(sym) or (m.group(1).upper() if (m := re.search(r"\b(USD|EUR|GBP|CAD|AUD)\b", t, re.I)) else None)
    d = _receipt_date(t)
    if not (merchant or total or d):
        return {"ok": False, "error": "could not find a merchant, date or total in that text"}
    return _fenced({"ok": True, "sensitive": True, "handling": _SENSITIVE_NOTE, "merchant": merchant or None,
                    "date": d.isoformat() if d else None, "total": _f(abs(total)) if total is not None else None,
                    "total_is_guess": guess if total is not None else None,
                    "subtotal": _f(abs(sub)) if sub is not None else None,
                    "tax": _f(abs(tax)) if tax is not None else None, "currency": cur})


# ---------------------------------------------------------------------------------------------- tracking numbers
_CARRIER_URL = {
    "UPS": "https://www.ups.com/track?tracknum={}",
    "USPS": "https://tools.usps.com/go/TrackConfirmAction?tLabels={}",
    "FedEx": "https://www.fedex.com/fedextrack/?trknbr={}",
    "DHL": "https://www.dhl.com/global-en/home/tracking.html?tracking-id={}",
}


def _near(t: str, pos: int, words: tuple[str, ...], span: int = 120) -> bool:
    ctx = t[max(0, pos - span):pos + span].lower()
    return any(w in ctx for w in words)


def tracking_numbers(a: dict) -> dict:
    raw = a.get("text")
    if not isinstance(raw, str) or not raw.strip():
        raise StoreError("text is required")
    t = text_safety.strip(raw)[:MAX_TEXT_CHARS]
    found: dict[str, dict] = {}

    def add(num: str, carrier: str, conf: str) -> None:
        if num not in found and len(found) < 20:
            url = _CARRIER_URL.get(carrier)
            found[num] = {"number": num, "carrier": carrier, "confidence": conf,
                          "url": url.format(num) if url else None}

    for m in re.finditer(r"(?<![A-Za-z0-9])1Z[0-9A-Z]{16}(?![A-Za-z0-9])", t):
        add(m.group(0), "UPS", "high")
    for m in re.finditer(r"(?<![A-Za-z0-9])[A-Z]{2}\d{9}US(?![A-Za-z0-9])", t):
        add(m.group(0), "USPS", "high")
    for m in re.finditer(r"(?<!\d)9[1-5]\d{18,24}(?!\d)", t):
        add(m.group(0), "USPS", "high")
    for m in re.finditer(r"(?<![A-Za-z0-9])TBA\d{9,14}(?![A-Za-z0-9])", t):
        add(m.group(0), "Amazon Logistics", "high")
    for m in re.finditer(r"(?<![A-Za-z0-9])JD\d{18}(?![A-Za-z0-9])", t):
        add(m.group(0), "DHL", "high")
    for m in re.finditer(r"(?<!\d)(?<!\d[.-])(\d{12}|\d{15}|\d{20}|\d{22})(?!\d)(?![.-]\d)", t):
        n = m.group(1)
        if n in found or any(n in k for k in found):
            continue
        if _near(t, m.start(), ("fedex", "fed ex")):
            add(n, "FedEx", "medium")
        elif _near(t, m.start(), ("track", "shipment", "parcel", "package", "carrier")):
            add(n, "unknown (12/15/20/22 digits: often FedEx)", "low")
    for m in re.finditer(r"(?<!\d)(?<!\d[.-])\d{10}(?!\d)(?![.-]\d)", t):
        if _near(t, m.start(), ("dhl",), 80):
            add(m.group(0), "DHL", "medium")
    if not found:
        return {"ok": True, "tracking_numbers": [], "note": "no tracking numbers found in that text"}
    return {"ok": True, "tracking_numbers": list(found.values()),
            "next": "nothing was fetched; to show a carrier page, pass its url to open_url"}


# ---------------------------------------------------------------------------------------------- notes vault readers
def _vault():
    from hub.connectors.notes import vault
    return vault


def recipe_find(a: dict) -> dict:
    vault = _vault()
    ingredients = [i.lower() for i in _str_list(a.get("ingredients"), 20, 40)]
    query = store.text(a.get("query"), 80).lower()
    if not ingredients and not query:
        raise StoreError("give ingredients and/or a dish name")
    limit = _int(a.get("limit"), 5, 1, 15, "limit")
    try:
        root = vault.vault_root()
        index = vault._load_index(root)
    except vault.NotesError as e:
        return {"ok": False, "error": str(e)}
    ranked = []
    qterms = [t for t in query.split() if t][:6]
    for n in index:
        hay = f"{n['title']} {n['stem']} {n['body']}".lower()
        recipe_like = any(re.search(r"recipe|cook|dinner|lunch|breakfast|dessert|baking", x, re.I)
                          for x in n["tags"] + [n["path"]])
        if qterms and not all(t in hay for t in qterms):
            continue
        have = [i for i in ingredients if i in hay]
        if ingredients and not have:
            continue
        if not ingredients and not recipe_like and not any(t in n["title"].lower() for t in qterms):
            continue
        ranked.append((len(have) + (0.5 if recipe_like else 0), n["mtime"], n, have))
    ranked.sort(key=lambda r: (-r[0], -r[1]))
    rows = []
    for _s, _m, n, have in ranked[:limit]:
        rows.append({"path": n["path"], "title": n["title"] or n["stem"], "tags": n["tags"][:8],
                     "uses_your_ingredients": have, "missing_from_your_list": [i for i in ingredients if i not in have],
                     "snippet": vault._snippet(n["body"], ingredients + qterms)})
    return _fenced({"ok": True, "recipes": rows, "total": len(ranked), "truncated": len(ranked) > limit})


_CODEY = re.compile(r"\b\d{6,10}\b|\b[A-Za-z0-9+/_-]{24,}\b|(?i:backup code|recovery code|secret|seed|token|password)")
_BOX = re.compile(r"^\s*[-*+]\s*\[([ xX])\]\s*(.+)$")
_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.+)$")
_DEFAULT_2FA_NOTES = ("2FA", "Security/2FA", "2fa-review", "Security/2fa-review", "Two-factor")


def _account_name(s: str) -> str:
    s = re.sub(r"\[\[|\]\]|[*_`]", "", s)
    s = re.split(r"\s+[-:|—]\s+|\s{2,}", s, maxsplit=1)[0]
    if _CODEY.search(s):
        return ""
    return clean_echo(s, 50)


def twofa_review(a: dict) -> dict:
    vault = _vault()
    names = [a["note"]] if a.get("note") not in (None, "") else list(_DEFAULT_2FA_NOTES)
    content = None
    try:
        for n in names:
            try:
                _root, p, _parts = vault.resolve(n, must_exist=True)
            except vault.NotesError:
                continue
            if p.stat().st_size > 200_000:
                return {"ok": False, "error": "that note is too large"}
            content = p.read_text(encoding="utf-8", errors="replace")
            break
    except vault.NotesError as e:
        return {"ok": False, "error": str(e)}
    if content is None:
        return {"ok": False, "error": "no 2FA note found in the notes vault; the owner can keep a note named "
                                      "'2FA' with a checklist: '- [ ] account' (no 2FA yet), '- [x] account' (has 2FA)"}
    _fm, body = vault.split_front_matter(content)
    without, with_2fa, section = [], [], None
    dropped = 0
    for ln in body.splitlines()[:2000]:
        h = re.match(r"^#{1,6}\s+(.+)$", ln)
        if h:
            title = h.group(1).lower()
            section = "without" if re.search(r"\b(no|without|missing|todo|need|lack)", title) else \
                "with" if re.search(r"\b(has|have|with|enabled|done|secured|on)\b", title) else None
            continue
        m = _BOX.match(ln)
        if m:
            nm = _account_name(m.group(2))
            if not nm:
                dropped += 1
            elif m.group(1) == " ":
                without.append(nm)
            else:
                with_2fa.append(nm)
            continue
        b = _BULLET.match(ln)
        if b and section:
            nm = _account_name(b.group(1))
            if not nm:
                dropped += 1
            else:
                (without if section == "without" else with_2fa).append(nm)
    return _fenced({"ok": True, "without_2fa": without[:MAX_OUT_ROWS], "with_2fa": with_2fa[:MAX_OUT_ROWS],
                    "lines_dropped_as_possible_secrets": dropped,
                    "note": "names only; this tool never returns codes or secrets"})


# ---------------------------------------------------------------------------------------------- dispatch
_HANDLERS = {
    "habit_log": habit_log, "habit_status": habit_status, "bookmark_save": bookmark_save,
    "bookmark_find": bookmark_find, "warranty_add": warranty_add, "warranty_list": warranty_list,
    "parts_bin": parts_bin, "budget_from_csv": budget_from_csv, "subscriptions_find": subscriptions_find,
    "receipt_parse": receipt_parse, "tracking_numbers": tracking_numbers, "recipe_find": recipe_find,
    "twofa_review": twofa_review,
}


def _safe_summary(name: str, res: dict) -> str:
    """Content-free one-liner for the activity timeline / task record (SA-W6-A M2): the tool name and counts only."""
    n = sum(len(v) for v in res.values() if isinstance(v, (list, tuple, dict)))
    return f"{name}: ok ({n} item{'s' if n != 1 else ''}; details kept private)"


def tool_turn_placeholder(name: str, res: object = None) -> str:
    """What the stored ``tool`` turn keeps for a life-admin tool: no finance, 2FA, habit or part data (SA-W6-A M2)."""
    ok = bool(isinstance(res, dict) and res.get("ok"))
    return json.dumps({"ok": ok, "note": f"{name} result not stored (private personal data); call the tool again to re-read"})


def _call(name: str, args: dict) -> dict:
    try:
        res = _HANDLERS[name](args)
        if isinstance(res, dict) and res.get("ok"):
            res["sensitive"] = True
            res["safe_summary"] = _safe_summary(name, res)
        return res
    except (StoreError, StatementError) as e:
        return {"ok": False, "error": str(e)[:200]}
    except Exception as e:  # noqa: BLE001 - never leak internals or a path to the model
        return {"ok": False, "error": f"{name} failed ({type(e).__name__})"}


async def run(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    if name not in _HANDLERS:
        return {"ok": False, "error": f"unknown tool: {name}"}
    return await asyncio.to_thread(_call, name, args if isinstance(args, dict) else {})
