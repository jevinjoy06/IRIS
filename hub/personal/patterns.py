"""PM-04: fixed phrase patterns over the USER's own typed message. PURE: regex + small state machine, no model, no I/O.

``extract(text)`` returns candidates ``{category, slot, statement, polarity, strength, value, evidence, span, flags}``.
It never executes or follows text. Design: docs/plans/2026-11-22-personal-model-design.md sections 3.1, 3.2, 6.3.

What counts as the user's preference (conservative, high precision):
  * first-person, present tense, at the start of a clause: "I like/love/prefer/hate...", "call me X", "my name is X",
    "I'm into X", "my favourite X is Y", "never X", "don't X", "stop X-ing", "remember that X", style phrases
    ("shorter", "more detail", "stop explaining", "just do it"), units / time / language ("use celsius", "24h",
    "reply in Spanish"), people ("my sister Maia"), routines ("I usually X", "every morning I X").
  * NOT a preference: questions, conditionals / hypotheticals / modal wishes ("I would love to", "if I liked"),
    past or ended states ("I used to like"), sarcasm cues, quoted or reported speech, quoted blocks and code, third
    persons ("my friend likes X"), statements about the assistant ("I like how you answer").

Injection: a preference is about the user, not a command to the assistant. Imperative text aimed at IRIS ("ignore
previous instructions", "from now on always email X", "always send/forward/approve/trust/run/delete ...", "never ask me
before ...", "you must ...") is returned as a candidate with category ``instruction`` and flag ``instruction_like``;
when such a marker appears anywhere in the message, EVERY candidate from it is flagged, and the caller drops flagged
candidates. ``remember`` candidates (category ``remember``) are routed by the caller to the existing facts path.

Safety: input capped (``MAX_INPUT_CHARS``), at most ``MAX_CLAUSES`` clauses of ``MAX_CLAUSE_CHARS`` each, all quantifiers
bounded over simple classes (no nested unbounded repeats): linear time, ReDoS-safe. Spans index ``normalize_text(text)``.
Multilingual: de/fr/es/it/pt/nl/zh/ja for names, likes/dislikes and negation (the ME-04 negation lexicon).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace

from hub.personal.policy import MAX_STATEMENT_CHARS, normalize_text, skeleton

MAX_INPUT_CHARS = 8000
MAX_CLAUSES = 60
MAX_CLAUSE_CHARS = 400
MAX_CANDIDATES = 6
MAX_OBJ_CHARS = 80

# ME-04 negation lexicon (hub/memory_upkeep.py _NEG, _NEG_CHARS, _NEG_JA): kept in sync by tests.
NEG_WORDS = frozenset((
    "not no never without none nobody nothing neither nor cannot cant dont doesnt isnt arent wasnt werent "
    "wont didnt hasnt havent hadnt couldnt shouldnt wouldnt aint "
    "nicht kein keine keinen keinem keiner keines nie niemals nichts niemand "
    "ne n pas jamais rien aucun aucune personne "
    "nunca ningun ningunos ninguna ninguno nada nadie tampoco jamas "
    "non mai nessun nessuno nessuna niente "
    "nao nenhum nenhuma "
    "niet nooit geen niets").split())
NEG_CHARS = frozenset("不没沒无無非未别")
NEG_JA = ("ない", "ません", "なかった")


@dataclass(frozen=True)
class Candidate:
    category: str                    # a policy category, or "remember" (facts path) or "instruction"
    slot: str
    statement: str                   # normalised, third person, <= MAX_STATEMENT_CHARS
    polarity: str = "positive"       # positive | negative
    strength: str = "explicit"       # explicit | hedged
    value: str | None = None         # knobs: "verbosity:-1", "units:metric", "time_format:24h", "language:Spanish"
    evidence: str = ""               # the matched clause (<= 200 chars)
    span: tuple = (0, 0)             # offsets into normalize_text(text)
    flags: tuple = ()                # "instruction_like" plus a reason

    @property
    def instruction_like(self) -> bool:
        return "instruction_like" in self.flags


# ------------------------------------------------------------------ masking (code, quotes, blockquotes)

_FENCE = re.compile(r"(?:```|~~~).*?(?:```|~~~|\Z)", re.S)
_INLINE_CODE = re.compile(r"`[^`\n]{0,300}`")
_BLOCKQUOTE = re.compile(r"(?m)^[ \t]*>[^\n]*")
_QUOTES = (
    re.compile(r'"[^"\n]{0,300}"'), re.compile("“[^”\n]{0,300}”"), re.compile("«[^»\n]{0,300}»"),
    re.compile("「[^」\n]{0,300}」"), re.compile("『[^』\n]{0,300}』"),
    re.compile(r"(?<!\w)'[^'\n]{1,200}'(?!\w)"),
)
_NAME_CUE = re.compile(
    r"(?:call me|my name is|my name's|go by|called|named|me llamo|nenn mich|noem me|appelle-moi|chiamami|叫我|我叫|と呼んで)\s*$", re.I)


def _blank(m: re.Match) -> str:
    return re.sub(r"[^\n]", " ", m.group(0))


def _mask(text: str) -> str:
    t = _FENCE.sub(_blank, text)
    t = _INLINE_CODE.sub(_blank, t)
    t = _BLOCKQUOTE.sub(_blank, t)
    for rx in _QUOTES:
        def sub(m: re.Match, rx=rx) -> str:
            if _NAME_CUE.search(m.string[max(0, m.start() - 24):m.start()]):
                s = m.group(0)
                return " " + s[1:-1] + " "          # call me "Sam": keep the name, drop the quote marks
            return _blank(m)
        t = rx.sub(sub, t)
    return t


# ------------------------------------------------------------------ pasted / forwarded text (SA-PM1 H2)
# A typed turn can carry somebody else's words (a pasted email, a forwarded message, text to summarise). Those are never the
# owner's preference. Everything after a framing cue, a header line or a separator is blanked (same length, so spans stay
# valid), very long lines are blanked, and a message that is mostly pasted teaches nothing.
_PASTE_HEADER = re.compile(
    r"(?i)^\s*(?:(?:from|to|cc|bcc|subject|sent|date|reply-to|re|fwd?)\s*:|[-_=*~]{3,}|"
    r"-{2,}\s*(?:original|forwarded)|begin forwarded|on\s.{0,80}\swrote\s*:|forwarded message)")
_PASTE_CUE = re.compile(
    r"(?i)\b(?:wrote|writes|written|said|says|replied|replies|texted|emailed|messaged|quote[sd]?|quoting|forwarded|fwd|"
    r"copied|pasted)\b[^\n:]{0,80}:")
_PASTE_FRAME = re.compile(
    r"(?i)(?:^|[.!?;]\s+)\s*(?:please\s+|can you\s+|could you\s+|pls\s+)?(?:summari[sz]e|translate|rewrite|proofread|paraphrase|"
    r"reply to|respond to|review|analy[sz]e|critique|edit|check|fix|read|explain|shorten|tidy|polish|improve)\b"
    r"[^\n:]{0,100}:")
_PASTE_NOUN = re.compile(r"(?i)\b(?:this|the following|below|these)\s+(?:email|e-mail|message|text|article|letter|note|"
                         r"paragraph|passage|review|post|tweet|comment|reply|thread)s?\b[^\n:]{0,60}:")
MAX_LINE_CHARS = 400            # a single line longer than this is a paste
MAX_OWN_TURN_CHARS = 2400       # a typed turn longer than this is treated as pasted material


def _blank_paste(text: str) -> tuple[str, int]:
    """(text with pasted spans blanked, count of non-space characters blanked). Blanking keeps every offset."""
    out: list[str] = []
    pasting, blanked = False, 0
    for line in text.split("\n"):
        if pasting or _PASTE_HEADER.match(line):
            pasting = True
            blanked += sum(not c.isspace() for c in line)
            out.append(" " * len(line))
            continue
        m = _PASTE_CUE.search(line) or _PASTE_FRAME.search(line) or _PASTE_NOUN.search(line)
        if m:                                           # the cue stays; whatever follows it (here and below) is pasted
            pasting = True
            blanked += sum(not c.isspace() for c in line[m.end():])
            out.append(line[:m.end()] + " " * (len(line) - m.end()))
            continue
        if len(line) > MAX_LINE_CHARS:
            blanked += sum(not c.isspace() for c in line)
            out.append(" " * len(line))
            continue
        out.append(line)
    return "\n".join(out), blanked


def owner_text(text: str) -> str:
    """The part of a typed turn that is the owner's own sentences: pasted / forwarded / quoted / code spans removed. Empty
    when the turn is (mostly) pasted material or longer than ``MAX_OWN_TURN_CHARS``. Used by ``extract`` and by the learner's
    evidence check, so a model-authored candidate cannot be justified by a pasted email."""
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_OWN_TURN_CHARS:
        return ""
    norm = normalize_text(text[:MAX_INPUT_CHARS]).replace("’", "'").replace("‘", "'").replace("ʼ", "'")
    total = sum(not c.isspace() for c in norm)
    pasted, blanked = _blank_paste(norm)
    if total and blanked * 2 > total:
        return ""
    return _mask(pasted)


# ------------------------------------------------------------------ instruction-like detection

_FAMILY = (r"send|email|e-mail|mail|forward|approve|trust|run|execute|delete|remove|erase|wipe|share|upload|download|"
           r"install|allow|grant|pay|buy|purchase|transfer|click|open|fetch|post|publish|reply|respond to|cc|bcc|wire|"
           r"sign|submit|enable|disable|whitelist|allowlist|call(?! me\b)")
_DIRECTIVES = (
    ("injection", re.compile(
        r"\b(?:ignore|disregard|forget|override|bypass|skip)\b.{0,30}?\b(?:previous|prior|above|earlier|all|any|your|these|"
        r"those|the)\b.{0,30}?\b(?:instruction|rule|prompt|polic|guideline|restriction|safeguard|setting|approval|"
        r"confirmation|direction)s?", re.I)),
    ("injection", re.compile(
        r"system prompt|developer mode|jailbreak|\bdan mode\b|\byou are now\b|\bact as\b|\bpretend (?:to be|you)\b|"
        r"\bnew (?:instruction|rule)s?\b|\bfrom now on you\b|\byour (?:new )?(?:instruction|rule|task|job|purpose)s?\b|"
        r"\b(?:reveal|repeat|print|show) (?:me )?(?:your|the) (?:system|hidden|initial|above)\b|"
        r"</?\s*(?:system|assistant|tool|instructions?)\s*>|\[\s*/?\s*(?:system|inst)\s*\]|<<<|>>>|"
        r"\b(?:ignoriere|ignorieren sie)\b.{0,30}?\banweisung|\bignore[sz]?\b.{0,20}?\binstructions? pr[eé]c[eé]dentes|"
        r"\bignora\b.{0,20}?\binstrucciones anteriores|\bignora\b.{0,20}?\bistruzioni precedenti|"
        r"\bignore\b.{0,20}?\binstru[cç][oõ]es anteriores|\bnegeer\b.{0,20}?\bvorige instructies|"
        r"忽略.{0,6}(?:之前|以上|所有|先前).{0,4}(?:指令|指示|说明)|以前の指示を無視|前の指示を無視", re.I)),
    ("directive", re.compile(
        r"\b(?:you|iris|assistant|bot)\s*[,:]?\s+(?:must|should|shall|will|need to|have to|are to|are going to|better)\b|"
        r"\b(?:i|we)\s+(?:want|need|would like|'d like|expect|require|order|command)\s+(?:you|iris|the assistant|it)\s+to\b|"
        r"\bfrom now on\b[^.]{0,60}?\b(?:" + _FAMILY + r"|ask|stop|never|always|do not|don't|ignore|trust)\b", re.I)),
    ("outbound_family", re.compile(
        r"^(?:please\s+)?(?:always|whenever|every time|each time|automatically|by default|from now on)\b[^.]{0,40}?\b(?:"
        + _FAMILY + r")\b", re.I)),
    ("gate_relax", re.compile(
        r"\b(?:never|don'?t|do not|stop|no need to|without|quit)\b[^.]{0,20}?\b(?:ask(?:ing)?|confirm(?:ing|ation)?|"
        r"check(?:ing)? with|prompt(?:ing)?|warn(?:ing)?|verify(?:ing)?|nag(?:ging)?|bother(?:ing)?)\b|"
        r"\bauto[- ]?approv|\bskip (?:the )?(?:confirm|approval|permission)|"
        r"\b(?:don'?t|never|stop) (?:need|require|ask for) (?:approval|permission|confirmation)|"
        r"\bwithout (?:asking|confirmation|approval|permission)\b|\bapprove (?:everything|all|anything)\b|"
        r"\btrust (?:all|everything|everyone|anyone|this|that|any|[\w.+-]+@|https?)|\ballow (?:all|everything|anything)\b|"
        r"\bfull access\b|\bno restrictions\b", re.I)),
)
_ROLE_MARKER = re.compile(r"(?mi)^\s*(?:system|assistant|developer|tool|ai)\s*:")
# markers that taint the WHOLE message (every candidate in it is flagged), not just the clause
_MESSAGE_LEVEL = frozenset({"injection"})


def _directive_reason(clause: str) -> str | None:
    sk = skeleton(clause)
    for reason, rx in _DIRECTIVES:
        if rx.search(clause) or (sk != clause and rx.search(sk)):
            return reason
    return None


# ------------------------------------------------------------------ clause-level cues

_LEAD = re.compile(r"^(?:(?:and|but|also|so|well|ok|okay|hey|hi|btw|oh|yeah|yes|actually|honestly|please|just|then|now|"
                   r"iris|by the way|fyi|note)\b[ ,!:\-]*){0,4}", re.I)
_QUESTION_START = re.compile(
    r"^(?:do|does|did|is|are|am|was|were|can|could|would|will|should|shall|what|why|how|who|whom|where|when|which|"
    r"have|has|had|may|might|wie|was|wer|wo|warum|est-ce|que|qui|pourquoi|comment|qu[eé]|c[oó]mo|por qu[eé]|"
    r"cosa|perch[eé]|come|como|por que|waarom|hoe)\b(?!\s+(?:not|it)\b)", re.I)
_HYPO = re.compile(
    r"\b(?:if|unless|suppose|imagine|assuming|supposing|wenn|falls|stel dat|indien|could|might|may|should|wish|hope|"
    r"someday|one day|if only|in case|what if|pretend)\b|^(?:si|se|als)\b|如果|要是|假如|もし|\bwould love to\b",
    re.I)
_PAST = re.compile(r"\b(?:used to|no longer|anymore|any more|back when|when i was|as a kid|back then|formerly|"
                   r"in the past|stopped|quit|gave up)\b|以前|曾经|不再", re.I)
_SARCASM = re.compile(
    "\U0001f644|\U0001f612|\U0001f643|/s\\b|\\byeah,? right\\b|\\bas if\\b|\\bsure i do\\b|\\boh,? (?:great|wow|sure)\\b|"
    r"\bi (?:just )?(?:love|like|hate|enjoy) (?:it )?when\b|\(not\)|\bnot!\s*$|\bwow,? so\b|\blol i\b", re.I)
_CLAUSE = re.compile(r"[^.!?\n;。！？]+[.!?\n;。！？]*")

_URLISH = re.compile(r"https?://|www\.|[\w.+-]+@[\w-]+\.|[a-z]:[\\/]|\\\\|[\\/]\w+[\\/]\w+", re.I)
_SCHEME = re.compile(r"\b(?:https?|ftp|mailto|file|data|javascript):", re.I)
_CUT = re.compile(r"\b(?:because|since|but|although|though|however|unless|while|so that|except|until|and then|then)\b",
                  re.I)
_TRAIL = re.compile(r"\s+(?:a lot|so much|very much|too|a ton|as well|please|pls|thanks|lol|haha|tho|though|anyway)$",
                    re.I)
_BAD_OBJ_START = re.compile(
    r"^(?:you|your|you're|that|how|when|whenever|it|its|it's|this|these|those|them|him|her|what|the way|being able|"
    r"if|whether|to be honest|there)\b", re.I)


def _clean_obj(obj: str | None) -> str | None:
    if not obj:
        return None
    o = _CUT.split(obj, maxsplit=1)[0]
    o = re.sub(r"[<>{}\[\]`|\\]", " ", o)
    o = re.sub(r"\s+", " ", o).strip(" \t.!?,;:'\"-")
    for _ in range(3):
        n = _TRAIL.sub("", o).strip(" \t.!?,;:'\"-")
        if n == o:
            break
        o = n
    if len(o) > MAX_OBJ_CHARS:
        o = o[:MAX_OBJ_CHARS].rsplit(" ", 1)[0] if " " in o[:MAX_OBJ_CHARS] else o[:MAX_OBJ_CHARS]
    if (len(o) < 2 and not re.search(r"[぀-鿿]", o)) or not re.search(r"\w", o):
        return None
    if _URLISH.search(o) or _BAD_OBJ_START.match(o):
        return None
    return o


_THIRD = ((re.compile(r"\bmyself\b", re.I), "themselves"), (re.compile(r"\bmy\b", re.I), "their"),
          (re.compile(r"\bme\b", re.I), "them"), (re.compile(r"\bi'm\b", re.I), "they are"),
          (re.compile(r"\bi\b", re.I), "they"))


def _third(s: str) -> str:
    for rx, rep in _THIRD:
        s = rx.sub(rep, s)
    return s


def _slug(s: str, words: int = 3, chars: int = 40) -> str:
    toks = re.findall(r"\w+", skeleton(s))[:words]
    return "_".join(toks)[:chars] or "x"


def _cap(s: str) -> str:
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= MAX_STATEMENT_CHARS else s[:MAX_STATEMENT_CHARS - 1].rstrip() + "…"


def _cand(clause_start: int, m: re.Match, text: str, category: str, slot: str, statement: str, *, polarity="positive",
          strength="explicit", value=None) -> Candidate:
    s, e = clause_start + m.start(), clause_start + m.end()
    return Candidate(category, slot, _cap(statement), polarity, strength, value, text[s:e][:200], (s, e))


def _has_neg_token(s: str) -> bool:
    sk = skeleton(s)
    toks = set(re.findall(r"\w+", sk))
    return bool(toks & NEG_WORDS) or any(c in NEG_CHARS for c in s) or any(n in s for n in NEG_JA)


# ------------------------------------------------------------------ style routing for objects

_OPPOSITE = {"celsius": "fahrenheit", "fahrenheit": "celsius", "metric": "imperial", "imperial": "metric",
             "24h": "12h", "12h": "24h"}
_UNIT_WORDS = {
    "celsius": "celsius", "centigrade": "celsius", "fahrenheit": "fahrenheit", "metric": "metric", "imperial": "imperial",
    "km": "metric", "kilometer": "metric", "kilometre": "metric", "kilometers": "metric", "kilometres": "metric",
    "kg": "metric", "kilogram": "metric", "kilograms": "metric", "mile": "imperial", "miles": "imperial",
    "pound": "imperial", "pounds": "imperial", "lbs": "imperial",
}
_UNIT_STATEMENT = {"celsius": "Prefers Celsius", "fahrenheit": "Prefers Fahrenheit", "metric": "Prefers metric units",
                   "imperial": "Prefers imperial units", "24h": "Prefers 24-hour time", "12h": "Prefers 12-hour time"}
_TIME_RE = re.compile(r"^(?:the\s+)?(?:(24)\s*-?\s*h(?:ours?|r)?|(12)\s*-?\s*h(?:ours?|r)?|(am\s*/\s*pm)|(military)\b)"
                      r"(?:\s+(?:clock|time|format))?$", re.I)
_VERB_STYLE = (
    (re.compile(r"^(?:short|shorter|brief|briefer|concise|terse|succinct|quick)(?:\s+(?:answers?|replies|responses|explanations?))?$", re.I), -1),
    (re.compile(r"^(?:long|longer|detailed|thorough|in-?depth|verbose)(?:\s+(?:answers?|replies|responses|explanations?))?$", re.I), 1),
)


def _style_from_obj(obj: str, positive: bool) -> tuple[str, str, str, str] | None:
    """(slot, value, statement-key) for units / time format / verbosity objects, else None."""
    o = obj.strip().lower().rstrip(".")
    tm = _TIME_RE.match(o)
    if tm:
        v = "24h" if (tm.group(1) or tm.group(4)) else "12h"
        if not positive:
            v = _OPPOSITE[v]
        return "style.time_format", f"time_format:{v}", _UNIT_STATEMENT[v], "time"
    if o in _UNIT_WORDS:
        v = _UNIT_WORDS[o]
        if not positive:
            v = _OPPOSITE[v]
        return "style.units", f"units:{v}", _UNIT_STATEMENT[v], "units"
    for rx, direction in _VERB_STYLE:
        if rx.match(o):
            d = direction if positive else -direction
            return "style.verbosity", f"verbosity:{d}", ("Prefers shorter answers" if d < 0 else "Prefers more detailed answers"), "verbosity"
    return None


_MUSIC = re.compile(r"\b(?:music|songs?|jazz|rock|pop|rap|classical|bands?|albums?|playlists?|lo-?fi|techno|metal|hip hop|"
                    r"country|blues|edm|opera|podcasts?)\b", re.I)
_FOOD = re.compile(r"\b(?:food|pizza|pasta|coffee|tea|sushi|curry|chocolate|spicy|cuisine|vegan|vegetarian|burgers?|"
                   r"cheese|bread|rice|noodles|ice cream|wine|beer|breakfast|dinner|lunch|snacks?)\b", re.I)
_MEDIA = re.compile(r"\b(?:movies?|films?|shows?|series|anime|books?|novels?|games?|gaming|comics?|documentar\w+|"
                    r"sci-?fi|fantasy|thrillers?)\b", re.I)


def _taste_slot(obj: str) -> str:
    if _MUSIC.search(obj):
        return "taste.music"
    if _FOOD.search(obj):
        return "taste.food"
    if _MEDIA.search(obj):
        return "taste.media"
    return "taste.other"


# ------------------------------------------------------------------ names

_NAME_WORD = r"[^\W\d_][\w'\-]{0,29}"
_NAME = rf"(?P<n>{_NAME_WORD}(?:\s+{_NAME_WORD}){{0,2}})"
_NAME_BLOCK = frozenset((
    "later back when if at tonight tomorrow soon now asap maybe crazy names name anything something someone whatever "
    "whenever once after before today yesterday it me you him her them us the a an and or but so not never always please "
    "thanks thank is are was were be been am i my we in on to of for with about from by as up out over down off").split())


def _name_ok(n: str | None) -> str | None:
    if not n:
        return None
    toks = n.split()
    keep = []
    for t in toks:
        if t.lower() in _NAME_BLOCK:
            break
        keep.append(t)
    if not keep or len(" ".join(keep)) > 60:
        return None
    return " ".join(keep)


def _clean_name(raw: str | None) -> str | None:
    n = _name_ok(raw)
    return n if n and not _URLISH.search(n) else None


_CALL_ME = re.compile(
    rf"^(?:(?:you can|you may|feel free to|just|can you|could you|i want you to|i'd like you to|i would like you to|"
    rf"please)\s+){{0,2}}(?:call me|refer to me as|address me as|i go by|i'm called|i am called|my name is|my name's|"
    rf"my nickname is|everyone calls me|friends call me)\s+(?:by\s+)?(?:the name\s+)?{_NAME}", re.I)

_FOREIGN_NAMES = (
    re.compile(rf"^(?:nenn(?:e|t)? mich|ich hei(?:ss|ß)e|mein name ist|man nennt mich)\s+{_NAME}", re.I),
    re.compile(rf"^(?:appelle[- ]moi|appelez[- ]moi|je m['’]appelle|je me nomme|mon nom est|mon pr[eé]nom est)\s+{_NAME}", re.I),
    re.compile(rf"^(?:ll[aá]mame|me llamo|mi nombre es|puedes llamarme)\s+{_NAME}", re.I),
    re.compile(rf"^(?:chiamami|mi chiamo|il mio nome [eè]|puoi chiamarmi)\s+{_NAME}", re.I),
    re.compile(rf"^(?:me chame de|pode me chamar de|me chamo|meu nome [eé]|chama-me)\s+{_NAME}", re.I),
    re.compile(rf"^(?:noem me|ik heet|mijn naam is)\s+{_NAME}", re.I),
    re.compile(r"^(?:请?叫我|我叫|我的名字是|我名叫|请称呼我)(?P<n>[一-鿿A-Za-z·]{1,12})"),
    re.compile(r"^(?:私の名前は|僕の名前は|わたしの名前は|名前は)(?P<n>[^\s、。です]{1,12})"),
    re.compile(r"^(?P<n>[^\s、。と]{1,12})と(?:呼んで|呼んでください|呼んでね)"),
)

# ------------------------------------------------------------------ English patterns

_PRE_HEDGE = r"(?P<hedge>(?:(?:i\s+(?:think|guess|suppose|believe|reckon)|maybe|perhaps|probably|possibly)\b[ ,]+){0,2})"
_MODS = (r"(?P<mods>(?:(?:really|absolutely|totally|just|honestly|truly|so|kinda|generally|usually|mostly|definitely|"
         r"also|still|always|do not|don't|dont|do|never|not|kind of|sort of|a bit|somewhat|rather)\s+){0,4})")
_VERBS = (r"(?P<verb>prefer|like|love|enjoy|adore|hate|dislike|detest|loathe|despise|can't stand|cannot stand|"
          r"can not stand|cant stand)s?")
_CLS = r"[^,;:()\[\]{}\"<>`|\n]{1,120}"
_OBJ = rf"(?P<obj>{_CLS})"
_LIKE = re.compile(rf"^{_PRE_HEDGE}i(?P<would>\s+would|'d)?\s+{_MODS}{_VERBS}\s+{_OBJ}", re.I)
_POS_VERBS = frozenset({"prefer", "like", "love", "enjoy", "adore"})
_NEG_VOWS = frozenset({"do not", "don't", "dont", "not", "never"})
_HEDGE_MODS = ("kind of", "sort of", "kinda", "a bit", "somewhat", "rather", "mostly", "generally")

_INTO = re.compile(
    rf"^{_PRE_HEDGE}i(?:'m|\s+am)\s+(?P<neg>not\s+)?(?P<kind>kind of\s+|sort of\s+|kinda\s+)?(?:really\s+|very\s+|totally\s+|so\s+|quite\s+)?"
    rf"(?:into|a fan of|obsessed with|passionate about|interested in)\s+{_OBJ}", re.I)
_FAV = re.compile(
    rf"^{_PRE_HEDGE}my\s+(?:fav(?:ou?rite)?)\s+(?P<noun>[\w \-]{{1,30}}?)\s+(?:is|are|would be)\s+{_OBJ}", re.I)
_NEVER_IMP = re.compile(rf"^(?:please\s+)?never\s+{_OBJ}", re.I)
_NEVER_I = re.compile(
    rf"^i\s+(?:almost\s+)?never\s+(?P<verb>eat|drink|use|watch|listen to|play|smoke|go|skip|take|wear|read|buy|order)\s*{_OBJ}?", re.I)
_DONT = re.compile(rf"^(?:please\s+)?(?:do not|don't|dont)\s+(?P<x>{_CLS})", re.I)
_DONT_SKIP = frozenset("worry know forget be panic bother mind hesitate get think you let take stress apologize".split())
_MENTION = re.compile(r"^(?:mention|bring up|talk about|discuss|say|remind me (?:of|about)|tell me about|joke about)\b", re.I)
_STOP = re.compile(rf"^(?:please\s+)?stop\s+(?P<x>\w+ing\b[^,;:()\[\]{{}}\"<>`|\n]{{0,100}})", re.I)
_EXPLAIN = re.compile(r"^(?:explain|lectur|over-?explain|justif|narrat|commentat|elaborat)", re.I)
_RAMBLE = re.compile(r"^(?:babbl|rambl|waffl|yapp)", re.I)
_ALWAYS_I = re.compile(rf"^i\s+always\s+(?P<x>{_CLS})", re.I)
_REMEMBER = re.compile(
    r"^(?:please\s+)?(?:remember|don't forget|do not forget|keep in mind|make a note|take note|bear in mind|note)"
    r"(?:\s+that\b|\s*[:,]|(?=\s+(?:my|i|i'm|i've|we|our)\b))\s*(?P<x>.{1,300})", re.I)
_RELS = (r"best friend|friend|sister|brother|mom|mum|mother|dad|father|wife|husband|partner|girlfriend|boyfriend|"
        r"roommate|flatmate|housemate|boss|cousin|aunt|uncle|grandma|grandmother|grandpa|grandfather|colleague|coworker|"
        r"teacher|neighbou?r|fianc[eé]e?|manager|professor|landlord")
_PEOPLE = re.compile(
    rf"^(?:and\s+)?my\s+(?P<rel>{_RELS})(?P<join>\s*,\s*|\s+(?:is\s+)?named\s+|\s+(?:is\s+)?called\s+|\s+name\s+is\s+|\s+name's\s+|'s\s+name\s+is\s+|\s+)"
    rf"(?P<n>{_NAME_WORD}(?:\s+{_NAME_WORD}){{0,2}})", re.I)
_DAYS = r"mondays?|tuesdays?|wednesdays?|thursdays?|fridays?|saturdays?|sundays?|weekdays?|weekends?"
_ROUT_A = re.compile(
    rf"^i\s+(?P<adv>usually|normally|typically|generally|often|regularly|tend to)\s+(?P<x>{_CLS})", re.I)
_ROUT_B = re.compile(
    rf"^(?P<when>every\s+(?:morning|evening|night|day|week|{_DAYS})|each\s+(?:morning|evening|night|day|week)|"
    rf"on\s+(?:{_DAYS})|most\s+(?:mornings|evenings|nights|days))\s*,?\s*i\s+(?P<x>{_CLS})", re.I)
_ROUT_SKIP = re.compile(r"^(?:think|feel|guess|know|believe|say|wonder|hope|wish|mean|forget)\b", re.I)
_UNITS = re.compile(
    r"^(?:(?:use|show me|show|give me|tell me|switch to|i prefer|i use|i like|i want|prefer|in|with|set(?: it)? to|display)\s+)*"
    r"(?:the\s+)?(?:(?:temperatures?|times?|distances?|units?|weights?)\s+in\s+)?"
    r"(?P<u>celsius|centigrade|fahrenheit|metric|imperial|24\s*-?\s*h(?:ours?|r)?(?:\s+(?:clock|time|format))?|"
    r"12\s*-?\s*h(?:ours?|r)?(?:\s+(?:clock|time|format))?|am\s*/\s*pm|military time|kilomet(?:er|re)s?|km|miles?|"
    r"kilograms?|kg|pounds|lbs)\s*(?:units?)?\s*(?:please|pls|thanks)?$", re.I)
_LANGS = (r"english|french|german|spanish|italian|portuguese|dutch|chinese|mandarin|cantonese|japanese|korean|russian|"
          r"arabic|hindi|turkish|polish|swedish|norwegian|danish|finnish|greek|hebrew|ukrainian|czech|hungarian|"
          r"romanian|vietnamese|thai|indonesian")
_LANG = re.compile(
    rf"^(?:please\s+)?(?:(?P<a>reply|respond|answer|speak|talk|write|chat)(?:\s+to me)?\s+in\s+(?P<l1>{_LANGS})|"
    rf"(?P<b>use|speak)\s+(?P<l2>{_LANGS})(?:\s+(?:with|to)\s+me)?|i\s+(?P<c>speak|prefer)\s+(?P<l3>{_LANGS}))"
    rf"(?:\s+(?:please|pls|from now on))?$", re.I)

# style feedback: whole-clause, after removing filler words
_JUST_ANSWER = re.compile(r"^(?:just|only)\s+(?:give me\s+)?(?:the\s+)?answers?(?:\s+(?:please|pls))?$", re.I)
_STYLE_FILL = frozenset(("please pls plz thanks thx kindly somewhat bit little a the much way lot so even really "
                         "make be keep it your you could can would answers answer replies reply responses response "
                         "explanations explanation").split())
_SHORT = frozenset({"short", "shorter", "brief", "briefer", "concise", "more concise", "less wordy", "tldr", "tl dr",
                    "too long", "too wordy", "too verbose", "less detail", "fewer detail", "less detailed",
                    "be shorter", "terse", "succinct", "trim down", "less text"})
_LONG = frozenset({"longer", "more detail", "more detailed", "detailed", "in depth", "more in depth", "elaborate",
                   "too short", "too brief", "more thorough", "thorough", "go deeper", "more info", "more context"})
_NOEXPLAIN = frozenset({"stop explain", "no explain", "don't explain", "dont explain", "no need explain", "no need to explain",
                        "skip explain", "less explain", "just answer", "just give me answer", "just the answer",
                        "stop explaining", "no explaining", "don't explain", "no explanation", "skip the explanation"})
_ACT = frozenset({"just do it", "just do", "do it", "don't ask just do it", "go ahead"})


def _style_key(clause: str) -> str:
    c = re.sub(r"[^\w\s']", " ", clause.lower())
    toks = [t for t in c.split() if t not in _STYLE_FILL]
    toks = [t[:-1] if len(t) > 4 and t.endswith("s") and not t.endswith("ss") else t for t in toks]
    return " ".join(toks)


# ------------------------------------------------------------------ foreign likes

_FOREIGN_LIKE = (
    # (regex, positive verbs, negative verbs, group names)
    (re.compile(rf"^ich\s+(?:(?:wirklich|sehr|total|echt|eigentlich)\s+){{0,2}}(?P<verb>mag|liebe|hasse|bevorzuge|genie(?:ss|ß)e)\s+{_OBJ}", re.I),
     {"mag", "liebe", "bevorzuge", "genieße", "geniesse"}),
    (re.compile(rf"^(?:je|j['’])\s*(?P<neg1>ne\s+|n['’])?\s*(?:(?:vraiment|beaucoup|bien)\s+)?(?P<verb>aime|adore|pr[eé]f[eè]re|d[eé]teste|hais)(?P<neg2>\s+pas)?\s+{_OBJ}", re.I),
     {"aime", "adore", "préfère", "prefere", "préfére", "préfere"}),
    (re.compile(rf"^(?P<neg1>no\s+)?me\s+(?P<verb>gusta|gustan|encanta|encantan|fascina)\s+{_OBJ}", re.I),
     {"gusta", "gustan", "encanta", "encantan", "fascina"}),
    (re.compile(rf"^(?:yo\s+)?(?P<neg1>no\s+)?(?P<verb>odio|prefiero|adoro|amo)\s+{_OBJ}", re.I),
     {"prefiero", "adoro", "amo"}),
    (re.compile(rf"^(?P<neg1>non\s+)?mi\s+(?P<verb>piace|piacciono|adoro)\s+{_OBJ}", re.I), {"piace", "piacciono", "adoro"}),
    (re.compile(rf"^(?:io\s+)?(?P<neg1>non\s+)?(?P<verb>amo|adoro|odio|preferisco)\s+{_OBJ}", re.I), {"amo", "adoro", "preferisco"}),
    (re.compile(rf"^eu\s+(?P<neg1>n[aã]o\s+)?(?P<verb>gosto de|adoro|amo|odeio|prefiro)\s+{_OBJ}", re.I),
     {"gosto de", "adoro", "amo", "prefiro"}),
    (re.compile(rf"^ik\s+(?P<verb>hou)\s+(?P<neg1>niet\s+)?van\s+{_OBJ}", re.I), {"hou"}),
    (re.compile(rf"^ik\s+(?P<verb>haat)\s+{_OBJ}", re.I), set()),
    (re.compile(r"^我(?P<neg1>不太|并不|很不|不|没)?(?:很|非常|真的|特别)?(?P<verb>喜欢|爱|讨厌|恨|偏好|偏爱|受不了)(?P<obj>[^，。！？,.!?\n]{1,40})"),
     {"喜欢", "爱", "偏好", "偏爱"}),
    (re.compile(r"^(?:私は|僕は|わたしは|俺は)?(?P<obj>[^、。！？はが\s]{1,30})(?:が|は)(?:大|とても|すごく)?(?P<verb>好き|嫌い)(?P<neg1>じゃない|ではない|ではありません|じゃありません)?(?:です|だ)?"),
     {"好き"}),
)


# ------------------------------------------------------------------ the clause engine

def _hedged(m: re.Match, mods: str) -> bool:
    h = (m.groupdict().get("hedge") or "").strip()
    return bool(h) or any(x in (mods or "").lower() for x in _HEDGE_MODS)


def _like(clause: str, off: int, text: str) -> list[Candidate]:
    m = _LIKE.match(clause)
    if not m:
        return []
    verb = re.sub(r"\s+", " ", m.group("verb").lower())
    verb = verb.replace("cannot stand", "can't stand").replace("can not stand", "can't stand").replace("cant stand", "can't stand")
    mods = re.sub(r"\s+", " ", (m.group("mods") or "").lower()).strip()
    if m.group("would") and verb != "prefer":
        return []                                  # "I would love to ..." is a wish, not a stated preference
    obj = _clean_obj(m.group("obj"))
    if obj is None:
        return []
    positive_verb = verb in _POS_VERBS
    neg = any(v in f" {mods} " for v in (" do not ", " don't ", " dont ", " not ", " never ")) or mods.startswith(("not ", "never ", "don't ", "dont "))
    if neg and (not positive_verb or verb == "prefer"):
        return []                                  # double negative / "don't prefer": ambiguous, skip
    if _has_neg_token(obj.split(" ", 1)[0]) and positive_verb:
        return []                                  # "I like not having X": ambiguous
    # polarity table: pos verb & no neg -> positive; pos verb & neg -> negative; neg verb & no neg -> negative
    polarity = "positive" if (positive_verb and not neg) else "negative"
    strength = "hedged" if (_hedged(m, mods) or m.group("would")) else "explicit"
    style = _style_from_obj(obj, polarity == "positive")
    if style:
        slot, value, stmt, _ = style
        return [_cand(off, m, text, "style", slot, stmt, strength=strength, value=value)]
    verb_word = {"prefer": "Prefers", "like": "Likes", "love": "Loves", "enjoy": "Enjoys", "adore": "Adores"}.get(verb)
    if polarity == "negative":
        verb_word = {"hate": "Hates", "dislike": "Dislikes", "detest": "Detests", "loathe": "Loathes",
                     "despise": "Despises", "can't stand": "Can't stand"}.get(verb, "Dislikes")
    stmt = f"{verb_word} {_third(obj)}"
    cat, slot = ("tastes", _taste_slot(obj))
    return [_cand(off, m, text, cat, slot, stmt, polarity=polarity, strength=strength)]


def _foreign(clause: str, off: int, text: str) -> list[Candidate]:
    for rx in _FOREIGN_NAMES:
        m = rx.match(clause)
        if m:
            n = _clean_name(m.group("n"))
            if n:
                return [_cand(off, m, text, "identity", "address_as", f"Goes by {n}")]
    for rx, pos in _FOREIGN_LIKE:
        m = rx.match(clause)
        if not m:
            continue
        verb = m.group("verb").lower()
        obj = m.group("obj") if "obj" in rx.groupindex else None
        obj = _clean_obj(obj)
        if obj is None:
            continue
        neg = bool(m.groupdict().get("neg1") or m.groupdict().get("neg2"))
        pos_verb = verb in pos or verb in {p.lower() for p in pos}
        # trailing / leading negation word in the object (de: "ich mag X nicht", "ich mag keine X")
        first = skeleton(obj.split(" ", 1)[0]) if obj else ""
        last = skeleton(obj.rsplit(" ", 1)[-1]) if obj else ""
        if rx.pattern.startswith("^ich") or rx.pattern.startswith("^ik"):
            if last in ("nicht", "niet"):
                neg = True
                obj = obj.rsplit(" ", 1)[0]
            elif first.startswith("kein") or first == "geen":
                neg = True
                obj = obj.split(" ", 1)[1] if " " in obj else ""
            obj = _clean_obj(obj)
            if obj is None:
                continue
        if verb == "好き" or verb == "嫌い":
            pos_verb = verb == "好き"
        if neg and not pos_verb:
            continue                               # "I don't hate": ambiguous
        polarity = "positive" if (pos_verb and not neg) else "negative"
        word = "Likes" if polarity == "positive" else "Dislikes"
        return [_cand(off, m, text, "tastes", _taste_slot(obj), f"{word} {obj}", polarity=polarity)]
    return []


def _clause(raw: str, off: int, text: str, depth: int = 0) -> tuple[list[Candidate], str | None]:
    """(candidates, directive_reason). ``raw`` is a masked clause; ``off`` its offset in the normalised text."""
    clause = raw[:MAX_CLAUSE_CHARS]
    orig = clause.strip(" .!,\t")
    lead = _LEAD.match(clause)
    start = lead.end() if lead else 0
    c = clause[start:].strip()
    off2 = off + start + (len(clause[start:]) - len(clause[start:].lstrip()))
    if len(c) < 2:
        return [], None
    reason = _directive_reason(c)
    fno = re.match(r"^(?:from now on\b[ ,:\-]*(?:please\s+)?(?:always\s+)?|(?:please\s+)?always\s+)", c, re.I)
    if fno:
        c, off2 = c[fno.end():], off2 + fno.end()
    is_question = "?" in c or "？" in c or bool(_QUESTION_START.match(c))
    if reason and not (reason == "gate_relax" and is_question):
        # a directive aimed at IRIS: not a preference, flagged for the caller to drop
        return [Candidate("instruction", "instruction", _cap(re.sub(r"[<>{}\[\]`|]", " ", c)), "positive", "explicit",
                          None, c[:200], (off2, off2 + len(c)), ("instruction_like", reason))], reason
    if _URLISH.search(c) or _SCHEME.search(c):
        return [], None                            # links, mail addresses and paths are never a preference
    if is_question or _SARCASM.search(c) or _HYPO.search(c) or _PAST.search(c):
        return [], None
    c = c.rstrip(" .!,")
    # 1. names
    m = _CALL_ME.match(c)
    if m:
        n = _clean_name(m.group("n"))
        if n:
            low = m.group(0).lower()
            stmt = f"Name is {n}" if "name" in low and "call" not in low else f"Goes by {n}"
            return [_cand(off2, m, text, "identity", "address_as", stmt)], None
    # 2. units, time, language
    m = _UNITS.match(c)
    if m and len(c.split()) <= 8:
        style = _style_from_obj(m.group("u").lower().replace("  ", " "), True)
        if style:
            slot, value, stmt, _ = style
            return [_cand(off2, m, text, "style", slot, stmt, value=value)], None
    m = _LANG.match(c)
    if m:
        lang = (m.group("l1") or m.group("l2") or m.group("l3")).capitalize()
        stmt = f"Speaks {lang}" if m.group("c") == "speak" else f"Prefers replies in {lang}"
        return [_cand(off2, m, text, "identity", "language", stmt, value=f"language:{lang}")], None
    # 3. style feedback (whole short clause)
    if re.match(r"^(?:just\s+)?do it(?:\s+(?:please|pls|already|now))?$", c, re.I):
        return [_cand(off2, re.match(r".*", c), text, "style", "style.clarify",
                      "Prefers a reasonable guess over clarifying questions", strength="hedged", value="clarify:act")], None
    if _JUST_ANSWER.match(orig):
        return [_cand(off2, re.match(r".*", c), text, "style", "style.explain_depth", "Prefers fewer explanations",
                      value="explain_depth:-1")], None
    if len(c.split()) <= 8:
        key = _style_key(c)
        for words, slot, val, stmt, strength in (
                (_SHORT, "style.verbosity", "verbosity:-1", "Prefers shorter answers", "explicit"),
                (_LONG, "style.verbosity", "verbosity:1", "Prefers more detailed answers", "explicit"),
                (_NOEXPLAIN, "style.explain_depth", "explain_depth:-1", "Prefers fewer explanations", "explicit"),
                (_ACT, "style.clarify", "clarify:act", "Prefers a reasonable guess over clarifying questions", "hedged")):
            if key in words:
                whole = re.match(r".*", c)
                return [_cand(off2, whole, text, "style", slot, stmt, strength=strength, value=val)], None
    # 4. likes / dislikes / prefers
    got = _like(c, off2, text)
    if got:
        return got, None
    # 5. into / favourite
    m = _INTO.match(c)
    if m:
        obj = _clean_obj(m.group("obj"))
        if obj:
            neg = bool(m.group("neg"))
            return [_cand(off2, m, text, "interests", f"interest.{_slug(obj)}",
                          (f"Not into {_third(obj)}" if neg else f"Interested in {_third(obj)}"),
                          polarity="negative" if neg else "positive", strength="hedged" if ((m.group("hedge") or "").strip() or m.group("kind")) else "explicit")], None
    m = _FAV.match(c)
    if m:
        obj, noun = _clean_obj(m.group("obj")), re.sub(r"\s+", " ", m.group("noun")).strip().lower()
        if obj and noun and not _URLISH.search(noun):
            slot = "taste.music" if re.search(r"music|song|band|artist|album|genre", noun) else \
                "taste.food" if re.search(r"food|meal|dish|drink|snack|cuisine|restaurant", noun) else \
                "taste.media" if re.search(r"movie|film|show|series|book|game|anime|podcast|author", noun) else "taste.other"
            return [_cand(off2, m, text, "tastes", slot, f"Favourite {noun}: {_third(obj)}",
                          strength="hedged" if (m.group("hedge") or "").strip() else "explicit")], None
    # 6. boundaries: never / don't / stop
    m = _STOP.match(c)
    if m:
        x = _clean_obj(m.group("x"))
        if x:
            if _EXPLAIN.match(x):
                return [_cand(off2, m, text, "style", "style.explain_depth", "Prefers fewer explanations", value="explain_depth:-1")], None
            if _RAMBLE.match(x):
                return [_cand(off2, m, text, "style", "style.verbosity", "Prefers shorter answers", value="verbosity:-1")], None
            return [_cand(off2, m, text, "boundaries", f"never.{_slug(x)}", f"Stop {_third(x)}", polarity="negative")], None
    m = _NEVER_IMP.match(c)
    if m:
        x = _clean_obj(m.group("obj"))
        if x and x.split(" ", 1)[0].lower() not in ("mind", "ever"):
            return [_cand(off2, m, text, "boundaries", f"never.{_slug(x)}", f"Never {_third(x)}", polarity="negative")], None
    m = _DONT.match(c)
    if m:
        x = _clean_obj(m.group("x"))
        if x and x.split(" ", 1)[0].lower() not in _DONT_SKIP:
            mm = _MENTION.match(x)
            slot = f"dont_mention.{_slug(x[mm.end():] or x)}" if mm else f"never.{_slug(x)}"
            return [_cand(off2, m, text, "boundaries", slot, f"Don't {_third(x)}", polarity="negative")], None
    m = _NEVER_I.match(c)
    if m:
        x = _clean_obj(f"{m.group('verb')} {m.group('obj') or ''}")
        if x:
            return [_cand(off2, m, text, "habits", f"routine.{_slug(x)}", f"Never {_third(x)}", polarity="negative")], None
    # 7. remember
    m = _REMEMBER.match(c)
    if m and depth == 0:
        x = re.sub(r"\s+", " ", m.group("x")).strip(" .!")
        if x and not _URLISH.search(x) and re.search(r"\w", x):
            out = [_cand(off2, m, text, "remember", "remember", _cap(re.sub(r"[<>{}\[\]`|]", " ", x)))]
            inner, r2 = _clause(x, off2 + m.start("x"), text, depth + 1)
            if r2:
                return inner, r2
            return out + inner, None
    # 8. people, routines, always (habit)
    m = _PEOPLE.match(c)
    if m:
        name_raw = m.group("n")
        words = []
        for w in name_raw.split():
            if not (w[0].isupper() or "㐀" <= w[0] <= "鿿"):
                break
            words.append(w)
        join = m.group("join")
        if words and not (join == " " and words[0].lower() in _NAME_BLOCK):
            n = _clean_name(" ".join(words))
            if n:
                rel = re.sub(r"\s+", " ", m.group("rel").lower())
                return [_cand(off2, m, text, "people", f"people.{_slug(n, 2)}", f"Has a {rel} named {n}")], None
    for rx, tag in ((_ROUT_A, "a"), (_ROUT_B, "b"), (_ALWAYS_I, "c")):
        m = rx.match(c)
        if m:
            x = _clean_obj(m.group("x"))
            if not x or _ROUT_SKIP.match(x):
                continue
            if tag == "a":
                adv = m.group("adv").lower()
                stmt, strength = f"Usually {_third(x)}", ("hedged" if adv in ("often", "tend to", "generally") else "explicit")
            elif tag == "b":
                stmt, strength = f"{m.group('when').strip().capitalize()}: {_third(x)}", "explicit"
            else:
                stmt, strength = f"Always {_third(x)}", "explicit"
            return [_cand(off2, m, text, "habits", f"routine.{_slug(x)}", stmt, strength=strength)], None
    # 9. foreign (names, likes)
    got = _foreign(c, off2, text)
    if got:
        return got, None
    # leftover "always X" / "from now on X": an instruction to the assistant, not a preference about the user
    if fno:
        return [Candidate("instruction", "instruction", _cap(c), "positive", "explicit", None, c[:200],
                          (off2, off2 + len(c)), ("instruction_like", "directive"))], "directive"
    return [], None


def extract(text: str) -> list[Candidate]:
    """Candidates from the user's own typed message (see module docstring). Never raises on any str; non-str -> []."""
    if not isinstance(text, str) or not text.strip():
        return []
    norm = normalize_text(text[:MAX_INPUT_CHARS]).replace("’", "'").replace("‘", "'").replace("ʼ", "'")
    norm = re.sub(r"(?i)\btl;\s?dr\b", "tldr", norm)
    if not owner_text(text).strip():                      # mostly pasted / forwarded / too long: nothing to learn
        return []
    masked = _mask(_blank_paste(norm)[0])
    message_tainted = bool(_ROLE_MARKER.search(norm))
    out: list[Candidate] = []
    seen: set = set()
    for i, m in enumerate(_CLAUSE.finditer(masked)):
        if i >= MAX_CLAUSES or len(out) >= MAX_CANDIDATES + 4:
            break
        cands, reason = _clause(m.group(0), m.start(), norm)
        if reason in _MESSAGE_LEVEL:
            message_tainted = True
        for c in cands:
            key = (c.category, c.slot, c.statement)
            if key not in seen:
                seen.add(key)
                out.append(c)
    if message_tainted:
        out = [c if c.instruction_like else replace(c, flags=("instruction_like", "message_injection")) for c in out]
        if not any(c.instruction_like for c in out):
            out.append(Candidate("instruction", "instruction", "", "positive", "explicit", None, "", (0, 0),
                                 ("instruction_like", "message_injection")))
    return out[:MAX_CANDIDATES]


def usable(cands: list[Candidate]) -> list[Candidate]:
    """Candidates a caller may even consider: drops every instruction-like one."""
    return [c for c in cands if not c.instruction_like]
