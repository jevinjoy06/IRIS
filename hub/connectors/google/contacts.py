"""Google Contacts search (People API ``people:searchContacts``), read-only.

Minimum scope: ``contacts.readonly`` (the narrowest scope that allows ``searchContacts``; the
``contacts.other.readonly`` scope covers only "other contacts"). The tool is a lookup, not an export:
a 2..100 character query is required, at most ``MAX_RESULTS`` people come back, there is no paging and no
"list everything" path. Only name, emails, phones and organization are requested (``readMask``); photos,
addresses, notes, birthdays, relationships and ids are never asked for, so they cannot reach the model.
Every text field is third-party data: it is flattened to display-safe single lines and the whole result is
wrapped as untrusted (taint ``private``) by ``tools.call``.
"""
from __future__ import annotations

from hub.connectors import contacts_budget
from hub.connectors.google import util
from hub.connectors.google.account import GoogleAccount
from hub.connectors.google.errors import ToolInputError

MAX_RESULTS = 10
DEFAULT_RESULTS = 5
MIN_QUERY = 2
MAX_QUERY = 100
MAX_VALUES = 5                 # emails / phones kept per person
READ_MASK = "names,emailAddresses,phoneNumbers,organizations"


def check_query(args: dict) -> str:
    q = util.as_text(args, "query", required=True, max_len=MAX_QUERY, single_line=True)
    q = util.no_control(q, "query").strip()
    if len(util._BIDI.sub("", q)) < MIN_QUERY:
        raise ToolInputError(f"'query' needs at least {MIN_QUERY} characters of a name, email or phone number. "
                             "Listing or exporting contacts is not supported.")
    return q


def _values(items, limit: int = MAX_VALUES) -> list[str]:
    out: list[str] = []
    for it in items if isinstance(items, list) else []:
        v = it.get("value") if isinstance(it, dict) else None
        if isinstance(v, str):
            v = util.oneline(v, 120)
            if v and v not in out:
                out.append(v)
        if len(out) >= limit:
            break
    return out


def normalize(person: dict) -> dict:
    """Allow-list projection: unknown or extra fields in the response are dropped."""
    person = person if isinstance(person, dict) else {}
    names = person.get("names") if isinstance(person.get("names"), list) else []
    name = next((util.oneline(n.get("displayName"), 120) for n in names if isinstance(n, dict) and n.get("displayName")), "")
    orgs = person.get("organizations") if isinstance(person.get("organizations"), list) else []
    org = next((o for o in orgs if isinstance(o, dict) and (o.get("name") or o.get("title"))), {})
    return {"name": name, "emails": _values(person.get("emailAddresses")), "phones": _values(person.get("phoneNumbers")),
            "organization": util.oneline(org.get("name") or "", 120), "title": util.oneline(org.get("title") or "", 120)}


def search(acct: GoogleAccount, args: dict) -> list[dict]:
    query = check_query(args)
    try:
        contacts_budget.check("google", query)         # per-task / hourly / daily caps + anti-enumeration (SA-W3 M3)
    except contacts_budget.ContactsBudgetExceeded as e:
        raise ToolInputError(str(e)) from None
    limit = util.clamp(args.get("max"), DEFAULT_RESULTS, 1, MAX_RESULTS)
    data = acct.request("people", "GET", "/people:searchContacts", params={
        "query": query, "readMask": READ_MASK, "pageSize": limit}, capability="contacts_read")
    results = data.get("results") if isinstance(data, dict) else None
    out = []
    for r in (results if isinstance(results, list) else [])[:limit]:
        c = normalize(r.get("person") if isinstance(r, dict) else None)
        if c["name"] or c["emails"] or c["phones"] or c["organization"]:
            out.append(c)
    return out


def search_tool(acct: GoogleAccount, args: dict) -> dict:
    return {"contacts": search(acct, args)}
