"""CSL-lite citation formatter (W6-12): APA 7 / MLA 9 / IEEE / Chicago (notes-bibliography entry) / BibTeX strings
from structured metadata. Pure code: no network, no files, no clock.

Rules (pinned by ``tests/test_scholar_tools.py``):

* NEVER INVENT. A field that is not in the metadata is not printed. A field the style REQUIRES for that kind of work is
  printed as ``[missing: year]`` and listed in ``missing``, so the owner sees the gap instead of a guess. Optional
  fields (volume, issue, pages, DOI, ...) are simply left out. A work type that was not given is inferred from the
  fields present and reported as ``type_assumed``.
* TITLES AS SUPPLIED. No case conversion (sentence/title case cannot be done reliably from a string): check the case
  against your style guide.
* UNTRUSTED TEXT. Every string is stripped of control / bidi / invisible characters, markup tags and extra
  whitespace, and length-capped. The metadata usually came from a third party; the caller marks the result untrusted.
* ITALICS are written as ``*text*`` (Markdown); BibTeX uses braces.

Metadata keys: ``type`` (article | conference | chapter | book | preprint | web), ``title``, ``authors`` (list of
``{"family","given"}`` / ``{"name"}`` for an organisation / a string ``"Given Family"`` or ``"Family, Given"``),
``year``, ``month``, ``container`` (journal, proceedings or book title), ``volume``, ``issue``, ``pages``,
``publisher``, ``place``, ``edition``, ``doi``, ``arxiv_id``, ``url``.
"""
from __future__ import annotations

import html
import re
from typing import Any

from hub import text_safety

STYLES = ("apa", "mla", "ieee", "chicago", "bibtex")
TYPES = ("article", "conference", "chapter", "book", "preprint", "web")
MAX_AUTHORS = 100
MAX_TITLE = 500
MAX_FIELD = 300
MAX_ITEMS = 25

_TAG = re.compile(r"<[^<>]{0,200}>")
_WS = re.compile(r"\s+")
DOI_RE = re.compile(r"10\.\d{4,9}/[-._;()/:A-Za-z0-9]{1,200}")
ARXIV_NEW = r"\d{4}\.\d{4,5}(?:v\d{1,3})?"
ARXIV_OLD = r"[a-z][a-z\-]{1,19}(?:\.[A-Z]{2})?/\d{7}(?:v\d{1,3})?"
ARXIV_RE = re.compile(rf"(?:{ARXIV_NEW}|{ARXIV_OLD})")
_URL = re.compile(r"https?://[A-Za-z0-9.-]{1,200}(?:[/?#][\x21-\x7e]{0,500})?")
_BIB_URL_UNSAFE = re.compile(r'[{}\\,@"%#~^&$_|<>`]')
_YEAR = re.compile(r"(?:1[5-9]|20)\d\d")
_PAGES = re.compile(r"[A-Za-z0-9]{1,10}(?:\s*[-–—]+\s*[A-Za-z0-9]{1,10})?")
_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
           "November", "December")
_ABBR = ("Jan.", "Feb.", "Mar.", "Apr.", "May", "Jun.", "Jul.", "Aug.", "Sep.", "Oct.", "Nov.", "Dec.")

REQUIRED = {
    "article": ("authors", "title", "container", "year"),
    "conference": ("authors", "title", "container", "year"),
    "chapter": ("authors", "title", "container", "year", "publisher"),
    "book": ("authors", "title", "year", "publisher"),
    "preprint": ("authors", "title", "year", "identifier"),
    "web": ("title", "url"),
}


def clean(v: Any, cap: int = MAX_FIELD) -> str:
    """Plain one-line text: invisible characters, markup tags, entities and runs of whitespace removed, capped."""
    if v is None or isinstance(v, (dict, list, tuple, set, bytes)):
        return ""
    s = text_safety.strip(str(v))
    for _ in range(2):                                   # tags first, then entities, then any tag the entities made
        s = _TAG.sub("", html.unescape(_TAG.sub("", s)))
    s = text_safety.strip(s)
    s = _WS.sub(" ", s).strip()
    return s[:cap].rstrip()


def clean_doi(v: Any) -> str:
    s = clean(v, 250)
    s = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", s, flags=re.I)
    return s if DOI_RE.fullmatch(s) else ""


def clean_arxiv(v: Any) -> str:
    s = clean(v, 80)
    s = re.sub(r"^(?:arxiv:\s*|https?://arxiv\.org/abs/)", "", s, flags=re.I)
    return s if ARXIV_RE.fullmatch(s) else ""


def clean_url(v: Any) -> str:
    s = clean(v, 600)
    return s if _URL.fullmatch(s) else ""


def clean_year(v: Any) -> str:
    s = clean(v, 12)
    m = re.match(r"(\d{4})(?!\d)", s)
    return m.group(1) if m and _YEAR.fullmatch(m.group(1)) else ""


def clean_pages(v: Any) -> str:
    s = clean(v, 30)
    if not _PAGES.fullmatch(s):
        return ""
    return re.sub(r"\s*[-–—]+\s*", "–", s)


def _author(a: Any) -> dict | None:
    if isinstance(a, dict):
        name = clean(a.get("name"), 150)
        fam, giv = clean(a.get("family"), 100), clean(a.get("given"), 100)
        if fam:
            return {"family": fam, "given": giv}
        return {"org": name} if name else None
    s = clean(a, 150)
    if not s:
        return None
    if "," in s:
        fam, _, giv = s.partition(",")
        return {"family": fam.strip(), "given": giv.strip()} if fam.strip() else None
    parts = s.split(" ")
    if len(parts) == 1:
        return {"org": s}
    return {"family": parts[-1], "given": " ".join(parts[:-1])}


_KEY_ALIASES = {"authors": ("author", "creators", "by"), "title": ("name", "headline"),
                "year": ("date", "published", "publication_date", "publicationdate", "issued"),
                "container": ("venue", "journal", "journal_title", "booktitle", "proceedings", "source_title"),
                "pages": ("page",), "url": ("link", "href", "pdf_url"), "arxiv_id": ("arxiv", "arxivid")}
_AUTHOR_SEP = re.compile(r"\s*;\s*|\s+(?:and|&)\s+|\s*,\s*(?:and|&)\s+|\s*&\s*", re.I)


def _alias_keys(meta: dict) -> dict:
    """Accept the usual alternative key names (venue, journal, author, date ...) so a record that came from a search
    result or a model's own wording still formats; the canonical key always wins when both are given."""
    out = dict(meta)
    for canon, alts in _KEY_ALIASES.items():
        if out.get(canon) in (None, "", [], {}):
            for alt in alts:
                if out.get(alt) not in (None, "", [], {}):
                    out[canon] = out[alt]
                    break
    if out.get("arxiv_id") in (None, "") and isinstance(out.get("id"), str) and ARXIV_RE.fullmatch(out["id"].strip()):
        out["arxiv_id"] = out["id"].strip()           # a paper_search record carries the arXiv id as ``id`` too
    return out


_INITIALS = re.compile(r"(?:[A-Z][a-z]?\.?[\s-]?){1,3}")


def _split_commas(seg: str) -> list[str]:
    bits = [b.strip() for b in seg.split(",") if b.strip()]
    if len(bits) < 2:
        return bits
    if len(bits) == 2 and not (" " in bits[0] and " " in bits[1]):
        return [seg.strip()]                                    # 'Zhang, Y.' / 'Zhang, Yu': one 'Family, Given'
    if len(bits) % 2 == 0 and all(_INITIALS.fullmatch(b) or len(b.split()) == 1 for b in bits[1::2])             and all(len(b.split()) == 1 for b in bits[0::2]):
        return [f"{bits[i]}, {bits[i + 1]}" for i in range(0, len(bits), 2)]   # 'Zhang, Y., Wang, J.'
    return bits                                                  # 'Yehao Kong, Jiaming Xu': 'Given Family' list


def split_author_string(text: str) -> list[str]:
    """'A. Zhang; J. Wang' / 'Zhang, Y., & Wang, J.' / 'Yehao Kong, Jiaming Xu and Y. Zhang' -> one string per author.
    A single 'Family, Given' (one comma, no separator) stays one author."""
    out: list[str] = []
    for seg in (p for p in _AUTHOR_SEP.split(text.strip()) if p and p.strip()):
        out += _split_commas(seg)
    return out[:MAX_AUTHORS] or [text.strip()]


def normalize(meta: Any) -> dict:
    """Validated, cleaned copy of the metadata with only the known keys. Never adds a value."""
    if not isinstance(meta, dict):
        raise ValueError("metadata must be an object")
    out: dict[str, Any] = {}
    meta = _alias_keys(meta)
    raw_authors = meta.get("authors")
    if isinstance(raw_authors, str):
        raw_authors = split_author_string(raw_authors)
    authors = []
    if isinstance(raw_authors, (list, tuple)):
        for a in list(raw_authors)[:MAX_AUTHORS]:
            n = _author(a)
            if n:
                authors.append(n)
    out["authors"] = authors
    out["title"] = clean(meta.get("title"), MAX_TITLE)
    out["year"] = clean_year(meta.get("year"))
    try:
        mo = int(str(meta.get("month")).strip())
        out["month"] = mo if 1 <= mo <= 12 else 0
    except (TypeError, ValueError):
        out["month"] = 0
    for k in ("container", "publisher", "place", "edition", "volume", "issue"):
        out[k] = clean(meta.get(k), 200 if k in ("container", "publisher") else 60)
    out["pages"] = clean_pages(meta.get("pages"))
    out["doi"] = clean_doi(meta.get("doi"))
    out["arxiv_id"] = clean_arxiv(meta.get("arxiv_id"))
    out["url"] = clean_url(meta.get("url"))
    t = clean(meta.get("type"), 20).lower()
    out["type"] = t if t in TYPES else ""
    out["type_assumed"] = False
    if not out["type"]:
        out["type_assumed"] = True
        out["type"] = ("preprint" if out["arxiv_id"] and not out["container"] else
                       "article" if out["container"] and (out["volume"] or out["issue"] or out["doi"]) else
                       "conference" if out["container"] else
                       "book" if out["publisher"] else "web")
    return out


# ------------------------------------------------------------------------------------------------ name helpers
def _initials(given: str, dots: bool = True) -> str:
    parts = []
    for tok in given.replace(".", ". ").split():
        sub = [p for p in tok.split("-") if p]
        parts.append("-".join((p[0].upper() + ("." if dots else "")) for p in sub))
    return " ".join(parts)


def _name_inv(a: dict) -> str:                            # "Family, Given"
    return a.get("org") or (f"{a['family']}, {a['given']}" if a["given"] else a["family"])


def _name_dir(a: dict) -> str:                            # "Given Family"
    return a.get("org") or (f"{a['given']} {a['family']}" if a["given"] else a["family"])


def _name_init_inv(a: dict) -> str:                       # "Family, G. M."
    if a.get("org"):
        return a["org"]
    return f"{a['family']}, {_initials(a['given'])}" if a["given"] else a["family"]


def _name_init_dir(a: dict) -> str:                       # "G. M. Family"
    if a.get("org"):
        return a["org"]
    return f"{_initials(a['given'])} {a['family']}" if a["given"] else a["family"]


def _join_and(items: list[str], oxford: bool = True, word: str = "and") -> str:
    if len(items) <= 1:
        return "".join(items)
    if len(items) == 2:
        return f"{items[0]} {word} {items[1]}" if not oxford or word != "&" else f"{items[0]}, {word} {items[1]}"
    return ", ".join(items[:-1]) + f", {word} " + items[-1]


def _end(s: str) -> str:
    s = s.rstrip()
    return s if s.endswith((".", "?", "!")) else s + "."


def _mark(field: str) -> str:
    return f"[missing: {field}]"


def _doi_url(m: dict) -> str:
    return f"https://doi.org/{m['doi']}" if m["doi"] else ""


def _arxiv_url(m: dict) -> str:
    return f"https://arxiv.org/abs/{m['arxiv_id']}" if m["arxiv_id"] else ""


def _link(m: dict) -> str:
    return _doi_url(m) or _arxiv_url(m) or m["url"]


def _missing(m: dict) -> list[str]:
    out = []
    for f in REQUIRED[m["type"]]:
        if f == "authors" and not m["authors"]:
            out.append("authors")
        elif f == "identifier":
            if not (m["arxiv_id"] or m["doi"] or m["url"]):
                out.append("arxiv_id/doi/url")
        elif f != "authors" and not m[f]:
            out.append(f)
    return out


def _it(s: str) -> str:
    return f"*{s}*"


# ------------------------------------------------------------------------------------------------ styles
def _apa(m: dict) -> str:
    au = [_name_init_inv(a) for a in m["authors"]]
    if len(au) > 20:
        who = ", ".join(au[:19]) + ", . . . " + au[-1]
    else:
        who = _join_and(au, word="&") if au else ("" if m["type"] == "web" else _mark("authors"))
    who = _end(who) if who else ""
    year = f"({m['year']})." if m["year"] else ("" if m["type"] == "web" else f"({_mark('year')}).")
    title = m["title"] or _mark("title")
    t = m["type"]
    if t == "article":
        vol = (_it(m["volume"]) if m["volume"] else "") + (f"({m['issue']})" if m["issue"] else "")
        src = ", ".join(x for x in (_it(m["container"]) if m["container"] else _mark("container"), vol,
                                    m["pages"]) if x)
        body = f"{_end(title)} {_end(src)}"
    elif t == "conference":
        src = _it(m["container"]) if m["container"] else _mark("container")
        body = f"{_end(title)} In {src}" + (f" (pp. {m['pages']})" if m["pages"] else "") + "."
    elif t == "chapter":
        body = (f"{_end(title)} In {_it(m['container']) if m['container'] else _mark('container')}"
                + (f" (pp. {m['pages']})" if m["pages"] else "") + f". {_end(m['publisher'] or _mark('publisher'))}")
    elif t == "book":
        ed = f" ({m['edition']} ed.)" if m["edition"] else ""
        body = f"{_it(title)}{ed}. {_end(m['publisher'] or _mark('publisher'))}"
    elif t == "preprint":
        body = f"{_it(title)}. " + (_it("arXiv") + "." if m["arxiv_id"] else "")
    else:
        body = _end(_it(title))
    link = _link(m)
    return _WS.sub(" ", f"{who} {year} {body} {link}".strip()).strip()


def _mla(m: dict) -> str:
    a = m["authors"]
    if not a:
        who = _mark("authors")
    elif len(a) == 1:
        who = _name_inv(a[0])
    elif len(a) == 2:
        who = f"{_name_inv(a[0])}, and {_name_dir(a[1])}"
    else:
        who = f"{_name_inv(a[0])}, et al"
    who = _end(who) if m["type"] != "web" or a else ""
    title = m["title"] or _mark("title")
    yr = m["year"] or _mark("year")
    t = m["type"]
    if t in ("article", "conference", "chapter"):
        parts = [_it(m["container"]) if m["container"] else _mark("container")]
        if t == "article":
            if m["volume"]:
                parts.append(f"vol. {m['volume']}")
            if m["issue"]:
                parts.append(f"no. {m['issue']}")
        elif m["publisher"]:
            parts.append(m["publisher"])
        parts.append(yr)
        if m["pages"]:
            parts.append(f"pp. {m['pages']}")
        if m["doi"]:
            parts.append(f"https://doi.org/{m['doi']}")
        elif m["url"]:
            parts.append(m["url"])
        body = f"“{_end(title)}” " + _end(", ".join(parts))
    elif t == "book":
        parts = [x for x in (m["edition"] and f"{m['edition']} ed.", m["publisher"] or _mark("publisher"), yr) if x]
        body = f"{_end(_it(title))} {_end(', '.join(parts))}"
    elif t == "preprint":
        parts = [_it("arXiv"), yr] + ([_link(m)] if _link(m) else [])
        body = f"“{_end(title)}” {_end(', '.join(parts))}"
    else:
        parts = [m["url"] or _mark("url")] + ([yr] if m["year"] else [])
        body = f"{_end(_it(title))} {_end(', '.join(reversed(parts)) if m['year'] else parts[0])}"
    return _WS.sub(" ", f"{who} {body}".strip())


def _ieee(m: dict) -> str:
    au = [_name_init_dir(a) for a in m["authors"]]
    if not au:
        who = _mark("authors")
    elif len(au) > 6:
        who = au[0] + " et al."
    else:
        who = _join_and(au)
    title = m["title"] or _mark("title")
    yr = m["year"] or _mark("year")
    when = (f"{_ABBR[m['month'] - 1]} " if m["month"] else "") + yr
    t = m["type"]
    if t == "article":
        parts = [_it(m["container"]) if m["container"] else _mark("container")]
        if m["volume"]:
            parts.append(f"vol. {m['volume']}")
        if m["issue"]:
            parts.append(f"no. {m['issue']}")
        if m["pages"]:
            parts.append(f"pp. {m['pages']}")
        parts.append(when)
        if m["doi"]:
            parts.append(f"doi: {m['doi']}")
        return _end(f"{who}, “{title},” " + ", ".join(parts))
    if t in ("conference", "chapter"):
        parts = [f"in {_it(m['container']) if m['container'] else _mark('container')}"]
        if m["publisher"]:
            parts.append(m["publisher"])
        parts.append(when)
        if m["pages"]:
            parts.append(f"pp. {m['pages']}")
        if m["doi"]:
            parts.append(f"doi: {m['doi']}")
        return _end(f"{who}, “{title},” " + ", ".join(parts))
    if t == "book":
        ed = f", {m['edition']} ed" if m["edition"] else ""
        place = f"{m['place']}: " if m["place"] else ""
        return _end(f"{who}, {_it(title)}{ed}. {place}{m['publisher'] or _mark('publisher')}, {yr}")
    if t == "preprint":
        ident = f"arXiv:{m['arxiv_id']}" if m["arxiv_id"] else (_doi_url(m) or m["url"] or _mark("arxiv_id/doi/url"))
        return _end(f"{who}, “{title},” {ident}, {when}")
    return _end(f"{who + ', ' if m['authors'] else ''}“{title}.” [Online]. Available: {m['url'] or _mark('url')}")


def _chicago(m: dict) -> str:
    a = m["authors"]
    if not a:
        who = _mark("authors")
    elif len(a) > 10:
        who = ", ".join([_name_inv(a[0])] + [_name_dir(x) for x in a[1:7]]) + ", et al"
    elif len(a) == 1:
        who = _name_inv(a[0])
    else:
        who = _join_and([_name_inv(a[0])] + [_name_dir(x) for x in a[1:]])
    who = _end(who) if (a or m["type"] != "web") else ""
    title = m["title"] or _mark("title")
    yr = m["year"] or _mark("year")
    t = m["type"]
    link = _link(m)
    if t == "article":
        vol = ", ".join(x for x in (m["volume"], f"no. {m['issue']}" if m["issue"] else "") if x)
        core = f"{_it(m['container']) if m['container'] else _mark('container')}" + (f" {vol}" if vol else "")
        core += f" ({yr})" + (f": {m['pages']}" if m["pages"] else "")
        body = f"“{_end(title)}” {_end(core)}"
    elif t in ("conference", "chapter"):
        core = f"In {_it(m['container']) if m['container'] else _mark('container')}" + (f", {m['pages']}" if m["pages"] else "")
        pub = ", ".join(x for x in ((f"{m['place']}: " if m["place"] else "") + m["publisher"] if m["publisher"] else "", yr) if x)
        body = f"“{_end(title)}” {_end(core)} {_end(pub)}"
    elif t == "book":
        ed = f" {m['edition']} ed." if m["edition"] else ""
        place = f"{m['place']}: " if m["place"] else ""
        pub = m["publisher"] or _mark("publisher")
        body = f"{_end(_it(title))}{ed} {_end(f'{place}{pub}, {yr}')}"
    elif t == "preprint":
        body = f"“{_end(title)}” " + (f"arXiv:{m['arxiv_id']}. " if m["arxiv_id"] else "") + _end(yr)
    else:
        body = _end(_it(title)) + (f" {_end(yr)}" if m["year"] else "")
    return _WS.sub(" ", f"{who} {body} {link}".strip()).strip()


def _bib_escape(s: str) -> str:
    return re.sub(r"([&%$#_{}])", r"\\\1", s.replace("\\", "")).replace("~", r"\~{}").replace("^", r"\^{}")


def _bib_url(u: str) -> str:
    """URL for a BibTeX field: percent-encode every character that could close the field, start an entry or be
    interpreted by TeX, so no URL can inject ``@preamble`` or unbalanced braces."""
    return _BIB_URL_UNSAFE.sub(lambda mo: "%{:02X}".format(ord(mo.group())), u)


def _bibtex(m: dict) -> str:
    kind = {"article": "article", "conference": "inproceedings", "chapter": "incollection", "book": "book",
            "preprint": "misc", "web": "misc"}[m["type"]]
    fam = re.sub(r"[^A-Za-z0-9]", "", (m["authors"][0].get("family") or m["authors"][0].get("org", "")) if m["authors"] else "")
    key = (fam or "ref") + (m["year"] or "")
    fields: list[tuple[str, str]] = []
    if m["authors"]:
        fields.append(("author", " and ".join(_name_inv(a) if not a.get("org") else "{" + a["org"] + "}" for a in m["authors"])))
    fields.append(("title", m["title"]))
    cont = {"article": "journal", "conference": "booktitle", "chapter": "booktitle"}.get(m["type"])
    if cont and m["container"]:
        fields.append((cont, m["container"]))
    for k, v in (("year", m["year"]), ("month", _MONTHS[m["month"] - 1][:3].lower() if m["month"] else ""),
                 ("volume", m["volume"]), ("number", m["issue"]), ("pages", m["pages"].replace("–", "--")),
                 ("publisher", m["publisher"]), ("address", m["place"]), ("edition", m["edition"]),
                 ("doi", m["doi"]), ("eprint", m["arxiv_id"]),
                 ("archiveprefix", "arXiv" if m["arxiv_id"] else ""), ("url", m["url"])):
        if v:
            fields.append((k, v))
    body = ",\n".join(f"  {k} = {{{_bib_url(v) if k == 'url' else _bib_escape(v) if k != 'doi' else v}}}" for k, v in fields if v)
    return f"@{kind}{{{key},\n{body}\n}}"


_FORMATTERS = {"apa": _apa, "mla": _mla, "ieee": _ieee, "chicago": _chicago, "bibtex": _bibtex}


def format_citation(meta: Any, style: str) -> dict:
    """``{"style","type","type_assumed","text","missing"}`` for one work. Raises ValueError on a bad style/metadata."""
    st = clean(style, 20).lower()
    if st not in _FORMATTERS:
        raise ValueError(f"style must be one of: {', '.join(STYLES)}")
    m = normalize(meta)
    return {"style": st, "type": m["type"], "type_assumed": m["type_assumed"],
            "text": _FORMATTERS[st](m), "missing": _missing(m)}
