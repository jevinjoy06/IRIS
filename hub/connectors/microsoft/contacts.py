"""Microsoft contacts search (Graph ``/me/contacts``), read-only.

Minimum scope: delegated ``Contacts.Read`` (the narrowest scope that reads the signed-in user's own contacts;
``Contacts.ReadWrite`` is never requested). A lookup, not an export: a 2..100 character query is required, at
most ``MAX_RESULTS`` people come back, the page chain is capped and there is no "list everything" path. Only
display name, emails, phones, company and job title are selected (``$select``); photos, addresses, notes,
birthdays and ids are never requested, so they cannot reach the model. The user's text is never concatenated
into OData raw: an email-shaped query goes into a ``$filter`` with every single quote doubled, anything else
into a ``$search`` phrase with quotes/backslashes removed. Every text field is third-party data, flattened to
display-safe lines; the whole result is wrapped as untrusted (taint ``private``) by ``tools.run``.
"""
from __future__ import annotations

import re
from typing import Any

from hub.connectors import contacts_budget
from hub.connectors.microsoft import inputs as inp
from hub.connectors.microsoft.connector import MicrosoftConnector

MAX_RESULTS = 10
DEFAULT_RESULTS = 5
MIN_QUERY = 2
MAX_QUERY = 100
MAX_VALUES = 5                 # emails / phones kept per person
MAX_PAGES = 2                  # the chain is capped even if Graph keeps offering nextLinks
SELECT = "displayName,emailAddresses,businessPhones,homePhones,mobilePhone,companyName,jobTitle"
_EMAILISH = re.compile(r"^[^\s@'\"\\()]{1,64}@[A-Za-z0-9.-]{1,190}$")


def check_query(args: dict) -> str:
    q = inp.text(args.get("query"), "query", required=True, limit=MAX_QUERY * 4)
    if len(q) > MAX_QUERY:
        raise inp.InputError(f"query is too long (max {MAX_QUERY} characters)")
    if len(q) < MIN_QUERY:
        raise inp.InputError(f"query needs at least {MIN_QUERY} characters of a name, email or phone number. "
                             "Listing or exporting contacts is not supported.")
    return q


def odata_literal(value: str) -> str:
    """A single-quoted OData string literal: the only delimiter is ``'``, escaped by doubling."""
    return "'" + value.replace("'", "''") + "'"


def build_params(query: str) -> dict[str, str]:
    params = {"$select": SELECT}
    if _EMAILISH.match(query):
        params["$filter"] = f"emailAddresses/any(a:a/address eq {odata_literal(query)})"
    else:
        phrase = re.sub(r'["\\]', " ", query)             # cannot close or escape the $search phrase
        phrase = " ".join(phrase.split())
        if len(phrase) < MIN_QUERY:
            raise inp.InputError("query must contain letters or digits of a name, email or phone number")
        params["$search"] = f'"{phrase}"'
    return params


def _values(items: Any, key: str | None = None) -> list[str]:
    out: list[str] = []
    for it in items if isinstance(items, list) else []:
        v = (it.get(key) if isinstance(it, dict) else None) if key else it
        if isinstance(v, str):
            v = inp.clean_line(v, 120).strip()
            if v and v not in out:
                out.append(v)
        if len(out) >= MAX_VALUES:
            break
    return out


def _lst(v: Any) -> list:
    return v if isinstance(v, list) else []


def normalize(c: Any) -> dict:
    """Allow-list projection: unknown or extra fields in the response are dropped."""
    c = c if isinstance(c, dict) else {}
    phones = _values(_lst(c.get("businessPhones")) + _lst(c.get("homePhones")) + [c.get("mobilePhone")])
    return {"name": inp.clean_line(c.get("displayName"), 120).strip().strip(), "emails": _values(c.get("emailAddresses"), "address"),
            "phones": phones, "organization": inp.clean_line(c.get("companyName"), 120).strip(),
            "title": inp.clean_line(c.get("jobTitle"), 120).strip()}


async def search(a: dict, c: MicrosoftConnector) -> dict:
    query = check_query(a)
    try:
        contacts_budget.check("microsoft", query)      # per-task / hourly / daily caps + anti-enumeration (SA-W3 M3)
    except contacts_budget.ContactsBudgetExceeded as e:
        raise inp.InputError(str(e)) from None
    limit = inp.clamp(a.get("max"), DEFAULT_RESULTS, 1, MAX_RESULTS)
    items, truncated = await c.graph.paged("/me/contacts", params=build_params(query), limit=limit, max_pages=MAX_PAGES)
    out = [n for n in (normalize(i) for i in items[:limit]) if n["name"] or n["emails"] or n["phones"] or n["organization"]]
    return {"contacts": out, "count": len(out), "truncated": truncated}
