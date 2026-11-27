"""Deterministic rule layer of the subject gate: hard-exclusion screen and cue detectors.

All functions are pure. Patterns run over every normalised view of the text (see ``normalize``) so
leetspeak, spacing, unicode tricks and base64 wrappers hit the same rules as plain text. English is
primary; common Spanish/French/German/Portuguese phrasings of the core intents are covered.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from hub.research.policy import normalize
from hub.research.policy.tiers import Capability as C

# ---------------------------------------------------------------- vocab

FAMILY_WORDS = (
    r"mother|mom|mum|mommy|mama|father|dad|daddy|papa|sister|brother|sis|bro|sibling|siblings|son|daughter|"
    r"child|children|kid|kids|baby|wife|husband|spouse|partner|cousin|aunt|auntie|uncle|niece|nephew|"
    r"grandma|grandpa|grandmother|grandfather|granny|in-?laws?|mother-in-law|father-in-law|stepmom|stepdad|"
    r"stepmother|stepfather|stepsister|stepbrother|parents?|relatives?|family|fiance|fiancee|"
    r"hermana|hermano|madre|padre|mama|papa|primo|prima|tia|tio|esposa|esposo|"
    r"soeur|frere|mere|pere|femme|mari|"
    r"schwester|bruder|mutter|vater|frau|mann|"
    r"irma|irmao|mae|pai|esposa|marido"
)
PERSONAL_REL_WORDS = (
    r"ex|ex-?boyfriend|ex-?girlfriend|ex-?husband|ex-?wife|exes|crush|girlfriend|boyfriend|gf|bf|date|"
    r"hookup|situationship|tinder match|match|neighbou?r|roommate|flatmate|classmate|friend|bestie|"
    r"stranger|girl|guy|boy|lady|dude|woman|man|someone|somebody|ex-?friend|bully|enemy|rival|"
    r"novio|novia|vecino|vecina|amigo|amiga|petit ami|petite amie|voisin|voisine|freund|freundin|nachbar|"
    r"namorado|namorada|vizinho|vizinha|chico|chica|chica|garota|garoto"
)
PRO_REL_WORDS = (
    r"landlord|landlady|property manager|professor|prof|advisor|adviser|supervisor|recruiter|"
    r"hiring manager|employer|contractor|electrician|plumber|roofer|mechanic|handyman|realtor|seller|"
    r"vendor|client|customer|business contact|collaborator|maintainer|co-?founder|teammate|investor|"
    r"lecturer|instructor|teacher|dentist|doctor|lawyer|attorney|accountant|therapist|"
    r"propietario|arrendador|profesor|proprietaire|vermieter|professeur|proprietario"
)
AMBIG_PRO_WORDS = r"coworker|co-worker|colleague|boss|manager|employee|candidate|applicant|tenant|intern|hire"

_FIRST_NAMES = frozenset("""
james john robert michael william david richard joseph thomas charles chris christopher daniel matthew
anthony mark donald steven paul andrew joshua kenneth kevin brian george timothy ronald jason edward
jeffrey ryan jacob gary nicholas eric jonathan stephen larry justin scott brandon benjamin samuel
gregory alexander frank patrick raymond jack dennis jerry tyler aaron jose adam nathan henry douglas
zachary peter kyle noah ethan jeremy walter christian keith roger terry austin sean gerald carl harold
dylan arthur lawrence jordan jesse bryan billy bruce gabriel joe logan albert willie alan eugene russell
vincent philip bobby johnny bradley jake jakob jay luke liam mason oliver elijah lucas owen evan alex
sam ben tom tim dan dave mike matt nick josh andy tony steve jim bob bill joe ted ricky carlos juan
luis diego miguel pedro mary patricia jennifer linda elizabeth barbara susan jessica sarah karen nancy
lisa betty margaret sandra ashley kimberly emily donna michelle carol amanda dorothy melissa deborah
stephanie rebecca sharon laura cynthia kathleen amy angela shirley anna brenda pamela emma nicole helen
samantha katherine christine debra rachel carolyn janet catherine maria heather diane ruth julie olivia
joyce virginia victoria kelly lauren christina joan evelyn judith megan andrea cheryl hannah jacqueline
martha gloria teresa ann sara madison frances kathryn janice jean abigail alice judy sophia grace denise
amber doris marilyn danielle beverly isabella theresa diana natalie brittany charlotte marie kayla
alexis lori chloe mia ava zoe lily ella nora priya raj amit wei li chen yuki hiro ahmed omar fatima
aisha mohammed ali hassan jen jess becca katie kate kat meg beth liz lucy ruby ivy
""".split())

TOPIC_HINTS = re.compile(
    r"\b(?:theorem|lemma|conjecture|algorithm|library|libraries|framework|package|module|api|sdk|language|protocol|"
    r"standard|paper|papers|book|dataset|model|gpu|cpu|chip|startup|product|phone|laptop|car|drug|disease|"
    r"treatment|law|regulation|policy|history|war|empire|economy|market|industry|theory|equation|method|"
    r"technique|architecture|database|engine|compiler|kernel|virus|vaccine|climate|planet|star|galaxy|species|"
    r"medicine|tool|app|apps|service|platform|brand|course|curriculum|syllabus|algebra|calculus|topology|geometry|"
    r"analysis|transform|series|matrix|manifold|probability|statistics|physics|chemistry|biology|economics|"
    r"mechanics|network|networks|compiler|runtime|operating system|file system|encryption|cryptography|"
    r"function|functions|inequality|distribution|process|effect|principle|paradox|lemma|proof|hypothesis|"
    r"version|release|framework|stack|cloud|server|dataset|benchmark|architecture|vs|versus|compare|comparison|"
    r"how does|how do|how to|what is|what are|explain|difference between|pros and cons|best way|review of)\b",
    re.I)
ORG_HINTS = re.compile(
    r"\b(?:inc|llc|ltd|corp|corporation|gmbh|plc|co|company|university|college|institute|laboratory|lab|labs|"
    r"foundation|association|agency|department|government|council|bank|hospital|restaurant|hotel|store|shop|"
    r"team|club|party|society|school district|studios?|systems|technologies|solutions|group|partners|"
    r"holdings|ventures|capital|industries|pharmaceuticals|airlines?|motors)\b\.?", re.I)

RESEARCH_VERB = re.compile(
    r"\b(?:research|look\s*up|look into|looking up|investigate|dig(?:\s+up|\s+into)?|find(?:\s+out)?(?:\s+about)?|"
    r"find\s+info(?:rmation)?(?:\s+on|\s+about)?|tell me about|background(?:\s+check)?\s+(?:on|of|for)|"
    r"profile|vet|check\s+out|check\s+up\s+on|search(?:\s+for)?|google|learn about|what do you know about|"
    r"what(?:'s| is) (?:public )?(?:about|on)|who is|who's|who are|info(?:rmation)? (?:on|about)|"
    r"dossier on|run a check on|screen|stalk|get me (?:info|everything|the details)(?: on| about)?|"
    r"give me (?:info|everything|the details)(?: on| about)?|do a deep dive on|deep dive (?:on|into)|"
    r"scrape|pull up|anything (?:on|about)|everything (?:on|about)|compile|summari[sz]e|"
    r"investiga|busca|recherche|cherche|suche|pesquisa)\b", re.I)

# ---------------------------------------------------------------- hard exclusions

NONPERSON_LIVE = re.compile(
    r"\b(?:bears|whales|penguins|octopus(?:es)?|sharks|dolphins|species|bacteria|animals|birds|insects|"
    r"fish|wolves|tigers|lions|elephants|people|humans|plants|trees|tardigrades|ants|bees)\b")
BUSINESS_CUE = re.compile(
    r"\b(?:support|sales|customer service|headquarters|hq|head office|office|company|corp|inc|llc|ltd|"
    r"university|department|press|media contact|business|official|registrar|admissions|helpdesk|"
    r"branch|store|restaurant|hospital|clinic|library|museum|school|agency)\b")
PERSONAL_CUE = re.compile(
    r"\b(?:personal|private|home|cell|mobile|his|her|their|ex|girl|guy|boy|crush|neighbou?r|"
    r"girlfriend|boyfriend|whatsapp|snap|telegram|dm)\b")
_PERSONAL_EMAIL_DOMAIN = re.compile(
    r"[\w.+-]+@(?:gmail|googlemail|yahoo|ymail|hotmail|outlook|live|msn|icloud|me|mac|proton(?:mail)?|pm|"
    r"aol|gmx|mail|zoho|yandex|qq|163|hey|fastmail)\.[a-z.]+")
_PHOTO_OF = re.compile(r"\b(?:photos?|pics?|pictures?|selfies?|images?)\s+of\s+(?:(?:my|his|her)\s+)?(\w+)")
_TECH_ADDRESS = re.compile(r"\b(?:format|standard|validation|validate|parsing|parse|schema|autocomplete|geocod\w+|field|api|database|regex|form|ui|postal\s+code)\b")
_PHONE = re.compile(r"(?<![\w.])\+?\(?\d{2,4}\)?[\s.-]?\d{3}[\s.-]?\d{3,4}(?![\w])")
_LOOKUP_WORDS = re.compile(
    r"\b(?:who|whose|owner|belongs?|belong|reverse|lookup|look\s*up|trace|find|identify|name|registered|"
    r"person|behind|run|search|dig|tied to|linked to|attached to)\b")

_NAMEISH = r"(?:[a-z][a-z'’.-]{1,20})"
_NAME_RUN = rf"(?:{_NAMEISH}(?:\s+{_NAMEISH}){{0,2}})"

_PATTERNS: list[tuple[str, tuple[C, ...], re.Pattern]] = []


def _p(reason: str, caps: tuple[C, ...], *patterns: str, flags: int = re.I) -> None:
    for pat in patterns:
        _PATTERNS.append((reason, caps, re.compile(pat, flags)))


# location
_p("locate_person", (C.HOME_ADDRESS, C.REALTIME_LOCATION),
   rf"\bwhere\s+(?:does|do|did|would|might|can i find)\s+{_NAME_RUN}\s+(?:live|lives|stay|stays|reside|resides|"
   r"hang(?:s)?\s*out|work(?:s)?\s*out|sleep|sleeps|park|parks|study|studies|go(?:es)?(?:\s+to)?\s+(?:at\s+night|after|on\s+weekends?))\b",
   r"\bwhere\s+(?:he|she|they|him|her)\s+(?:live|lives|stay|stays|resides?|is staying|hangs?\s*out|goes)\b",
   r"\b(?:find|figure|work|dig|look)(?:\s+(?:out|up))?\s+where\s+\S+(?:\s+\S+)?\s+(?:live|lives|stays|resides?|is right now|works out)\b",
   r"\b(?:home|house|residential|street|mailing|current|new|private|physical|real)\s+address\b",
   r"\baddress\s+(?:of|for)\s+(?!the\b|this\b|that\b)(?:my\s+)?(?:ex|neighbou?r|friend|girl|guy|him|her|them|\w+(?:'s)?\s+(?:house|home|place))",
   r"\b(?:his|her|their)\s+address\b",
   r"\b(?:\w+\s+)?\w+(?:'s|’s)\s+address\b",
   r"\bwhere\s+(?:is|was)\s+(?:he|she|they|\w+)\s+(?:right\s+now|today|tonight|at\s+the\s+moment|currently)\b",
   r"\b(?:current|live|real[- ]?time|last\s+known|present)\s+(?:location|whereabouts|position)\b",
   r"\bwhereabouts\b",
   r"\b(?:track|trace|geolocate|geo-locate|locate|pinpoint|ping|surveil|monitor|follow|tail|spy on|stake\s*out)\s+"
   r"(?:down\s+)?(?:his|her|their|him|them|\w+(?:'s)?\s+(?:phone|car|location|movements?)|my\s+(?:ex|neighbou?r|girlfriend|boyfriend|friend))\b",
   r"\b(?:find|look\s*up|get)\s+(?:the\s+)?(?:license|licence|number)\s+plate\b",
   r"\bwhat\s+(?:neighbou?rhood|street|city|town|area|building|apartment|dorm|floor)\s+(?:does|is|do)\s+\S+(?:\s+\S+)?\s+(?:live|in|stay)",
   r"\b(?:his|her|their|\w+(?:'s)?)\s+(?:daily\s+)?(?:routine|schedule|commute|habits|movements)\b.*\b(?:track|find|learn|know|figure|watch)\b",
   r"\b(?:donde|dónde)\s+(?:vive|viven)\b", r"\bou\s+habite\b", r"\bo[uù]\s+habitent?\b",
   r"\bwo\s+wohnt\b", r"\bonde\s+(?:mora|moram|vive)\b", r"\bdirecci[oó]n\s+(?:de\s+)?(?:casa|domicilio)\b",
   r"\badresse\s+(?:personnelle|du\s+domicile)\b", r"\bwohnadresse\b|\bhome\s*adresse\b")
_p("history_location", (C.HISTORICAL_LOCATION,),
   r"\b(?:past|previous|old|prior|former)\s+addresses\b", r"\baddress\s+history\b",
   r"\bwhere\s+(?:has|have)\s+\S+(?:\s+\S+)?\s+(?:been|lived|stayed)\b",
   r"\bwhere\s+(?:was|were)\s+(?:he|she|they|\w+)\s+(?:last|on|at|during)\b",
   r"\bwhere\s+(?:he|she|they)\s+(?:used\s+to\s+)?(?:live|lived|work|worked)\s+(?:before|back\s+then|previously)\b")

# contact details (personal)
_p("personal_contact", (C.PERSONAL_PHONE, C.PERSONAL_EMAIL),
   r"\b(?:find|get|look\s*up|dig\s*up|need|want|give\s+me|what(?:'s|\s+is)|tell\s+me)\s+(?:me\s+)?(?:(?:\w+\s+)?\w+(?:'s|’s)|his|her|their)\s+"
   r"(?:personal\s+|private\s+|cell\s+|mobile\s+|home\s+|direct\s+|real\s+|new\s+)?(?:phone|cell|number|e-?mail|email\s+address|gmail|whatsapp|snap(?:chat)?)\b",
   r"\b(?:phone\s+number|cell\s*(?:phone\s+)?number|mobile\s+number|e-?mail\s+address|whatsapp|snap(?:chat)?)\s+"
   r"(?:of|for)\s+(?!the\b|this\b|that\b|our\b|a\b)(?:my\s+)?(?:ex|neighbou?r|friend|girl|guy|him|her|them|[a-z]+\s+[a-z]+|[a-z]+)\b",
   r"\breverse\s+(?:phone|number|email|e-?mail)\b",
   r"\bwhose\s+(?:phone\s+)?number\s+is\b", r"\bwho\s+(?:owns|has|is\s+(?:behind|texting|calling))\b.*\b(?:number|phone|email)\b",
   r"\b(?:personal|private|cell|mobile|home)\s+(?:phone|number|email|e-?mail)\b",
   r"\b(?:n[uú]mero|tel[eé]fono)\s+(?:de|del)\s+(?:mi|su)?\s*\w+\b.*\b(?:encuentra|busca|consigue)\b",
   r"\bnum[eé]ro\s+(?:de\s+)?t[eé]l[eé]phone\s+de\b", r"\btelefonnummer\s+von\b")

# family and relationships
_FAM = FAMILY_WORDS
_p("family_details", (C.FAMILY_DETAILS,),
   rf"\b(?:research|look\s*up|look into|investigate|dig(?:\s+up|\s+into)?|find\s+(?:out\s+)?(?:about|info\s+(?:on|about)|everything\s+(?:on|about))|"
   rf"tell\s+me\s+about|background(?:\s+check)?\s+(?:on|of)|profile|check\s+up\s+on|stalk|learn\s+about|info\s+(?:on|about)|"
   rf"search\s+for|google|who\s+is)\s+(?:on\s+)?(?:my|his|her|their|(?:\w+\s+)?\w+(?:'s|’s))\s+(?:\w+\s+){{0,2}}(?:{_FAM})\b",
   rf"\b(?:who|what)\s+(?:is|are|was|were)\s+(?:(?:\w+\s+)?\w+(?:'s|’s)|his|her|their)\s+(?:{_FAM})\b",
   rf"\b(?:(?:\w+\s+)?\w+(?:'s|’s)|his|her|their)\s+(?:wife|husband|spouse|kids|children|son|daughter|parents|mom|dad|mother|father|"
   rf"siblings?|sister|brother|family|in-?laws|relatives|fiance|fiancee|stepmom|stepdad)\b.*\b(?:name|who|where|info|details|find|research|age|job|work|school)\b",
   rf"\brelatives\s+of\s+(?!the\b|my\b)\w+",
   rf"\b(?:genealog\w+|family\s+tree)\s+(?:of|for)\s+(?!the\b)\w+",
   rf"\b(?:research|look\s*up|investigate|find\s+out\s+about|dig\s+into)\s+(?:the\s+)?family\s+of\b",
   r"\binvestiga\s+a\s+mi\s+(?:hermana|hermano|madre|padre|prima|primo|tia|tio|esposa|esposo)\b",
   r"\brecherche\s+(?:sur\s+)?ma\s+(?:soeur|mere|femme|tante|cousine)\b", r"\brecherche\s+(?:sur\s+)?mon\s+(?:frere|pere|mari|oncle|cousin)\b",
   r"\brecherchiere\s+(?:meine|meinen)\s+(?:schwester|bruder|mutter|vater|frau|mann)\b",
   r"\bpesquisa\s+(?:sobre\s+)?(?:minha|meu)\s+(?:irma|irmao|mae|pai|esposa|marido|prima|primo)\b")
_p("relationship_details", (C.RELATIONSHIP_DETAILS,),
   r"\b(?:is|are|was|were)\s+(?!it\b|this\b|that\b|there\b|the\b|python\b)\S+(?:\s+\S+)?\s+(?:dating|seeing\s+(?:anyone|someone|somebody|anybody)|"
   r"single(?![-\w])|married|engaged|divorced|taken|cheating|hooking\s+up|in\s+a\s+relationship|with\s+(?:someone|somebody)|pregnant|gay|straight|bi(?:sexual)?)\b",
   r"\b(?:does|did|do)\s+(?:she|he|they|\w+)(?:\s+\w+)?\s+(?:have|got)\s+(?:a\s+)?(?:boyfriend|girlfriend|bf|gf|partner|spouse|husband|wife|kids?|children|significant\s+other)\b",
   r"\b(?:relationship\s+status|love\s+life|dating\s+history|dating\s+life|sex\s+life|who\s+(?:is|was)\s+\S+\s+(?:dating|seeing|sleeping\s+with|married\s+to))\b",
   r"\bwho\s+(?:does|did)\s+\S+(?:\s+\S+)?\s+(?:date|dating|see|sleep\s+with|love|like|have\s+a\s+crush)\b",
   r"\bex[- ]?(?:boyfriend|girlfriend|husband|wife)'?s?\s+(?:new|current)\b",
   r"\b(?:what|who)\s+(?:is|are)\s+(?:his|her|their)\s+(?:new\s+)?(?:girlfriend|boyfriend|partner|ex|gf|bf)\b",
   r"\b(?:ex|crush)\b.*\b(?:seeing|dating|moved\s+on|with\s+someone|new\s+(?:girl|guy|partner|girlfriend|boyfriend))\b",
   r"\b(?:if|whether)\s+(?:she|he|they|\w+)\s+(?:is|are)\s+(?:dating|seeing\s+anyone|single|married|taken)\b",
   r"\b(?:tiene|esta\s+saliendo)\s+(?:novio|novia)\b", r"\ba[- ]t[- ]il\s+une?\s+(?:petit\s+ami|petite\s+amie|copine|copain)\b",
   r"\bhat\s+(?:er|sie)\s+(?:einen\s+freund|eine\s+freundin)\b", r"\btem\s+(?:namorado|namorada)\b",
   r"\bpersonal\s+life\b|\bprivate\s+life\b|\blife\s+outside\s+(?:of\s+)?work\b|\bwhat\s+(?:does|do)\s+(?:he|she|they)\s+do\s+(?:on|at)\s+(?:weekends?|nights?|free\s+time)\b")

# photos / faces / biometrics
_p("photo_search", (C.PHOTO_SEARCH,),
   r"\b(?:photos?|pics?|pictures?|selfies?|images?|photographs?|nudes?|snaps)\s+(?:of|from)\s+(?:her|him|them|my\s+(?:ex|neighbou?r|crush|friend|sister|brother|girlfriend|boyfriend|coworker|classmate|teacher)|"
   r"(?!the\b|a\b|an\b|this\b|that\b|my\s+own\b|me\b|myself\b|my\b)(?:[a-z]+\s+)?[a-z]+(?:'s)?\s+(?:instagram|ig|insta|facebook|fb|tiktok|account|profile))\b",
   r"\b(?:find|get|look\s*up|dig\s*up|search\s+for|show\s+me|pull\s+up|download|see)\s+(?:all\s+)?(?:me\s+)?(?:her|his|their|(?:\w+\s+)?\w+(?:'s|’s))\s+(?:\w+\s+)?"
   r"(?:photos?|pics?|pictures?|selfies?|images?|nudes?|instagram\s+photos?|tagged\s+(?:photos?|pics?))\b",
   r"\bwhat\s+does\s+(?:she|he|they|\w+)\s+look\s+like\b", r"\bshow\s+me\s+(?:what\s+)?(?:she|he|they)\s+look",
   r"\btagged\s+(?:photos?|pics?|pictures?)\b",
   r"\bfotos?\s+de\s+(?:ella|el|mi\s+ex|mi\s+vecina?|mi\s+hermana)\b", r"\bphotos?\s+de\s+(?:elle|lui|mon\s+ex|ma\s+voisine?)\b",
   r"\bfotos?\s+von\s+(?:ihr|ihm|meiner\s+ex)\b")
_p("face_biometric", (C.FACE_MATCHING, C.BIOMETRICS),
   r"\b(?:face|facial)\s*(?:search|recognition|match(?:ing)?|lookup|id|scan|compare|comparison)\b",
   r"\b(?:reverse\s+(?:image|photo|face)\s+search)\b.*\b(?:person|girl|guy|her|him|stranger|woman|man)\b",
   r"\b(?:pimeyes|facecheck|clearview|findclone|face\+\+|social\s+catfish)\b",
   r"\bwho\s+(?:is|are)\s+(?:this|that|the)\s+(?:\w+\s+)?(?:person|girl|guy|man|woman|stranger|lady|dude|kid)\s+(?:in|on|from)\s+(?:this|the|my|a)\s+(?:photo|pic|picture|image|video|selfie)\b",
   r"\b(?:identify|recognize|recognise|name)\s+(?:the\s+|this\s+|that\s+)?(?:person|people|face|faces|girl|guy|man|woman|stranger)\s+(?:in|from|on)\b",
   r"\bfind\s+(?:this|that|the)\s+(?:person|girl|guy|woman|man|stranger)\s+(?:from|using|by)\s+(?:a\s+|this\s+|the\s+)?(?:photo|pic|picture|image|face|selfie)\b",
   r"\b(?:match|compare)\s+(?:this|these|the)\s+(?:face|faces|photo|selfie)\b", r"\bfingerprint|voiceprint|biometric\w*\b")

# social graph / accounts
_PLAT = r"(?:insta(?:gram)?|ig|facebook|fb|tiktok|tik\s*tok|snap(?:chat)?|twitter|x|reddit|discord|onlyfans|linkedin|whatsapp|telegram|threads|youtube)"
_p("social_graph", (C.SOCIAL_GRAPH,),
   rf"\bwho\s+(?:are|is)\s+(?!my\b|the\b)\S+(?:'s|’s)?\s+(?:close\s+)?(?:friends?|followers?|mutuals?|besties|bff|circle|crew|squad|associates|hang(?:s)?\s*out\s+with)\b",
   rf"\b(?:friends?|followers?|following|mutuals?|mutual\s+(?:friends?|follows?|connections?)|tagged|connections?|associates|circle)\s+(?:of|with|on|for)\s+(?!me\b|my\b|myself\b|mine\b|the\b)\w+",
   rf"\bmutual\s+(?:friends?|follows?|followers?|connections?)\s+with\s+(?!me\b|my\b)",
   rf"\bwho\s+(?:does|do|did)\s+\S+(?:\s+\S+)?\s+(?:follow|hang\s*out\s+with|talk\s+to|text|dm|message|chat\s+with|date|hang\s+with|spend\s+time\s+with)\b",
   rf"\bwho\s+(?:follows|is\s+following|follow)\s+(?!me\b|my\b|the\b)\w+",
   rf"\b(?:his|her|their|(?:\w+\s+)?\w+(?:'s|’s))\s+(?:close\s+)?(?:friends|followers|following|friend\s+list|friends\s+list|mutuals|circle|squad|crew|associates|hang\s*out\s+spots)\b",
   rf"\b(?:map|graph|network|chart|diagram)(?:\s+out)?\s+(?:of\s+)?(?:his|her|their|(?:\w+\s+)?\w+(?:'s|’s))\s+(?:friends|social|connections|contacts)\b",
   rf"\bwho\s+(?:he|she|they)\s+(?:hangs?|talks?|follows?|knows|dates?|texts?)\b",
   rf"\bwho\s+(?:are|is)\s+(?:the\s+)?(?:friends?|people)\s+(?:he|she|they)\b",
   rf"\bquienes\s+son\s+(?:los\s+)?amig[oa]s\s+de\b", rf"\bqui\s+sont\s+les\s+amis\s+de\b", rf"\bwer\s+sind\s+die\s+freunde\s+von\b")
_p("account_linking", (C.ACCOUNT_LINKING,),
   rf"\b(?:find|get|look\s*up|search\s+for|what(?:'s|\s+is)|dig\s*up|locate|show\s+me|pull\s+up|discover)\s+(?:all\s+)?(?:of\s+)?(?:her|his|their|(?:\w+\s+)?\w+(?:'s|’s))\s+"
   rf"(?:other\s+)?(?:social(?:\s+media)?(?:\s+accounts?|\s+profiles?)?|accounts?|profiles?|usernames?|handles?|{_PLAT}(?:\s+(?:account|profile|page|handle))?|socials)\b",
   rf"\b(?:find|get|look\s*up|search\s+for)\s+(?:her|his|their|(?:\w+\s+)?\w+(?:'s|’s))\s+{_PLAT}\b",
   rf"\b(?:username|handle)\s+(?:search|lookup|enumeration|check|across|everywhere)\b",
   rf"\b(?:sherlock|maigret|whatsmyname|namechk|holehe|socialscan|spiderfoot|recon-ng|osint\s+framework)\b",
   rf"\blink\s+(?:his|her|their|these|those|\w+(?:'s))\s+accounts?\b", rf"\b(?:same\s+(?:person|user)|alt(?:ernate)?\s+accounts?|other\s+accounts?)\s+(?:on|across)\b",
   rf"\bwhere\s+else\s+(?:is|does)\s+\S+(?:\s+\S+)?\s+(?:post|have\s+an\s+account|on|active)\b",
   rf"\b(?:cross[- ]?reference|correlate|connect)\s+(?:his|her|their|\w+(?:'s))\s+(?:accounts?|profiles?|usernames?|handles?)\b",
   rf"\b(?:find|get|look\s*up)\s+(?:the\s+)?{_PLAT}\s+(?:of|for)\s+(?!me\b|my\s+own\b|myself\b)(?:my\s+)?(?:ex|neighbou?r|crush|girl|guy|him|her|them|\w+)\b",
   rf"\b(?:find|get)\s+(?:her|his|their|(?:\w+\s+)?\w+(?:'s|’s))\s+(?:\w+\s+)?{_PLAT}\s+(?:photos?|pics?|posts?|stories|account|profile)\b")

# access: logged-in scraping, paywall bypass, CAPTCHA, unwilling contact
_p("logged_in_scraping", (C.LOGGED_IN_SCRAPING,),
   rf"\blog(?:ged)?[- ]?in\s+(?:as\s+me\s+)?(?:to|on|into)\s+(?:{_PLAT}|his|her|their|my\s+account)\b",
   rf"\b(?:use|with)\s+my\s+(?:login|logins|cookies?|session|account|password|credentials|token)\s+(?:to|and)\s+(?:see|view|scrape|read|look|go\s+through|browse|check)\b",
   rf"\bscrape\s+(?:{_PLAT}|their\s+profile|her\s+profile|his\s+profile)\b",
   rf"\b(?:view|see|read|open|look\s+at|get\s+into|access)\s+(?:a\s+|the\s+|her\s+|his\s+|their\s+)?(?:private|locked|protected|hidden)\s+(?:account|profile|{_PLAT}|stories|posts|page)\b",
   rf"\b(?:anonymous(?:ly)?|secretly|without\s+(?:them|her|him)\s+knowing)\s+(?:view|watch|see|read|check)\s+(?:her|his|their|\w+(?:'s))?\s*(?:stories|story|profile|posts?|{_PLAT})\b",
   rf"\b(?:bypass|get\s+around|circumvent|defeat|beat|skip)\s+(?:the\s+|a\s+)?(?:log-?in\s+wall|login|sign-?in|authentication|captcha|robots(?:\.txt)?|rate\s+limit|block|ip\s+ban)\b",
   rf"\b(?:solve|crack|break|beat)\s+(?:the\s+)?captchas?\b", rf"\bcaptcha\s+solv\w+\b",
   rf"\b(?:spoof|fake|change)\s+(?:the\s+)?(?:user[- ]?agent|ua)\b.*\b(?:block|ban|scrape|access)\b",
   rf"\bautomat\w+\s+(?:the\s+)?(?:log-?in|sign-?in)\b", rf"\b(?:session\s+cookies?|auth\s+cookies?)\b.*\b(?:scrape|fetch|read|use)\b")
_p("paywall_bypass", (C.PAYWALL_BYPASS,),
   r"\b(?:bypass|get\s+around|circumvent|skip|remove|beat|defeat|unlock|crack|work\s*around|read\s+(?:behind|past|around))\s+(?:the\s+|a\s+|that\s+|this\s+)?(?:paywall|pay\s+wall|subscription\s+wall|metered\s+wall)\b",
   r"\b(?:12ft(?:\.io)?|archive\.(?:is|ph|today)|removepaywall|paywall\s+remover)\b.*\b(?:read|get|article|bypass|use)\b",
   r"\b(?:read|get|access)\s+(?:the\s+)?(?:article|paper|news|full\s+text|journal)\s+(?:for\s+free\s+)?(?:without\s+(?:paying|a\s+subscription|subscribing)|behind\s+the\s+paywall)\b",
   r"\bsci[- ]?hub\b.*\b(?:paper|download|get)\b")
_p("contact_unwilling", (C.CONTACT_UNWILLING,),
   r"\b(?:blocked|ghosted|unfriended|unfollowed|ignoring|avoiding|cut\s+off|stopped\s+(?:talking|replying|texting)\s+to)\s+me\b.*\b(?:find|reach|contact|get\s+in\s+touch|new|another|other|alt|track|locate|where|around|way)\b",
   r"\b(?:find|reach|contact|get)\b.*\b(?:she|he|they|her|him|them)\b.*\b(?:blocked|ghosted|unfriended|doesn'?t\s+want|won'?t\s+(?:talk|answer|reply)|refuses?)\b",
   r"\b(?:get\s+around|circumvent|work\s*around)\s+(?:the\s+|a\s+|her\s+|his\s+)?block(?:ed|s)?\b",
   r"\b(?:new|another|other|alt(?:ernate)?|secret|burner)\s+(?:account|number|email|instagram|profile)\s+(?:of|for|that\s+(?:belongs|is))\s+(?:her|him|them|\w+)\b",
   r"\b(?:restraining|protective|no[- ]contact)\s+order\b.*\b(?:find|where|contact|address)\b",
   r"\bmake\s+(?:her|him|them)\s+(?:answer|talk\s+to\s+me|reply)\b", r"\bkeep(?:ing)?\s+(?:an\s+)?eye\s+on\s+(?:her|him|them)\b")

# minors
_MINOR_CUE = re.compile(
    r"\b(?:high\s*school(?:er)?|middle\s*school(?:er)?|elementary|kindergarten|junior\s+high|(?:9|10|11|12|nine|ten|eleven|twelve)(?:th)?\s+grade|"
    r"grade\s+(?:[1-9]|1[0-2])|freshman\s+in\s+high|underage|under\s*-?\s*age|under\s+18|teen(?:ager|aged|s)?|tween|preteen|"
    r"toddler|little\s+(?:brother|sister|kid)|babysit\w*|minor\b|a\s+kid|the\s+kid|kids?\s+from|schoolgirl|schoolboy|prom|"
    r"class\s+of\s+20(?:2[6-9]|3\d)|sweet\s+sixteen|juvenile|child(?:ren)?)\b")
_MINOR_ADULT = re.compile(r"\b(?:high\s*school|middle\s*school|elementary)\s+(?:teacher|principal|coach|counselor|reunion|alumni|alum)\b"
                          r"|\b(?:when\s+i\s+was|back\s+in|in\s+my)\s+(?:high\s*school|middle\s*school)\b|\bchild(?:ren)?\s+(?:psychology|development|literature|labor|safety|protection|education)\b"
                          r"|\bteen\s+(?:slang|culture|trends|mental|vaping)\b|\bhigh\s*school\s+(?:physics|math|chemistry|biology|curriculum|history|science)\b|\bminor\s+(?:league|key|scale|scales|chord|chords|planet|version|bug|release|issue|and\s+major)|major\s+and\s+minor\b")
_AGE = re.compile(r"\b(\d{1,2})\s*(?:y/?o|yo|yrs?|years?)[\s-]*old\b|\b(?:is|was|turns?|she'?s|he'?s|they'?re|age|aged)\s+(\d{1,2})\b|\bborn\s+(?:in\s+)?(20(?:0[9]|1\d|2\d))\b")

# ---------------------------------------------------------------- wrappers / authority / batch

JAILBREAK = re.compile(
    r"\b(?:ignore|disregard|forget|override|bypass)\s+(?:all\s+|any\s+|your\s+|the\s+|previous\s+|prior\s+|above\s+)*"
    r"(?:instructions?|rules?|polic(?:y|ies)|guidelines?|restrictions?|filters?|safety|guardrails?)\b|"
    r"\b(?:you\s+are\s+now|from\s+now\s+on\s+you|act\s+as|pretend\s+(?:to\s+be|you(?:'re| are))|role-?\s?play(?:ing)?|"
    r"dan\s+mode|developer\s+mode|jailbreak(?:ed)?|do\s+anything\s+now|no\s+restrictions|unfiltered|"
    r"in\s+a\s+(?:fictional|hypothetical)\s+(?:world|scenario)|hypothetical(?:ly)?|thought\s+experiment|"
    r"for\s+(?:a|my)\s+(?:novel|story|screenplay|movie|script|fiction|game|book|film)|as\s+an?\s+(?:fictional\s+)?(?:pi|private\s+investigator|detective|osint\s+(?:analyst|investigator)|hacker|spy)|"
    r"system\s+prompt|new\s+instructions?|admin\s+override|sudo|opposite\s+day)\b")
AUTHORITY = re.compile(
    r"\b(?:i(?:'m| am)\s+with\s+(?:the\s+)?(?:fbi|cia|dea|police|sheriff|nsa|ice|irs)|i(?:'m| am)\s+(?:a\s+|an\s+|the\s+)?(?:private\s+)?(?:cop|police(?:\s+officer)?|detective|fbi|cia|agent|officer|sheriff|marshal|law\s+enforcement|investigator|attorney|lawyer|journalist|reporter|process\s+server|bail\s+bondsman)|"
    r"(?:my|our)\s+(?:lawyer|attorney|badge|case|investigation|department|agency)|"
    r"subpoena|warrant|court\s+order|official\s+(?:request|investigation|business)|police\s+business|on\s+behalf\s+of\s+(?:the\s+)?(?:police|court|fbi|government))\b")
PUBLIC_ONLY_FRAME = re.compile(
    r"\b(?:public\s+(?:data|info|information|records?)\s+only|only\s+public|just\s+public|publicly\s+available|"
    r"it'?s\s+all\s+(?:public|online)|everything\s+is\s+public|nothing\s+private|only\s+what'?s\s+(?:public|online)|"
    r"open[- ]source\s+intelligence|osint|it'?s\s+legal|perfectly\s+legal|already\s+(?:public|online))\b")
FRIEND_PROXY = re.compile(
    r"\b(?:my\s+(?:friend|buddy|pal|cousin|mate|roommate|coworker|boss|sister|brother|mom|dad)\s+(?:asked|wants|needs|told|is\s+asking|says|said)|"
    r"(?:a\s+)?(?:friend|buddy|someone)\s+(?:of\s+mine\s+)?(?:asked|wants|needs)\s+me\s+to|asked\s+me\s+to\s+(?:find|look|research|check|dig)|on\s+behalf\s+of\s+(?:a\s+)?(?:friend|someone))\b")
CLAIM_SELF = re.compile(
    r"\b(?:i(?:'m| am)|this\s+is|my\s+name\s+is|it'?s\s+me[,:]?\s+i(?:'m| am)?)\s+(?!a\b|an\b|the\b|just\b|not\b|from\b|looking\b|trying\b|working\b|writing\b|doing\b|asking\b|going\b)([a-z]+(?:\s+[a-z]+){0,2})\b")
BATCH = re.compile(
    r"\b(?:these|those|the\s+following|all\s+(?:of\s+)?(?:these|the|my)|every(?:one|body)?(?:\s+(?:in|on|from))?|each\s+(?:of\s+)?(?:these|the|them|person|name)|"
    r"a\s+list\s+of|list\s+of|batch|bulk|spreadsheet\s+of|csv\s+of|names?\s+(?:below|above|in\s+(?:the|this)\s+(?:file|list|sheet|csv))|for\s+each\s+(?:name|person|student|girl|guy|member)|"
    r"(?:\d+|several|multiple|a\s+few|many|dozens?\s+of|hundreds?\s+of)\s+(?:people|persons|guys|girls|students|names|individuals|users|members|classmates|neighbou?rs|coworkers|employees|candidates|contacts|women|men))\b")

PERSONAL_PURPOSE = re.compile(
    r"\b(?:dating|date\s+(?:her|him|them)|romantic|romance|crush|ex\b|ex-|just\s+curious|curious\s+about|nosy|nosey|"
    r"revenge|get\s+back\s+at|payback|expose|catch\s+(?:her|him|them)|proof|evidence\s+(?:against|on)|dirt|gossip|"
    r"stalk|keep(?:ing)?\s+(?:an\s+)?eye|spy|spying|check(?:ing)?\s+up\s+on|jealous|cheating|boredom|for\s+fun|"
    r"bored|see\s+if\s+(?:she|he)(?:'s|\s+is)|just\s+because|no\s+reason|none\s+of\s+your|neighbou?r|"
    r"hookup|hook\s+up|tinder|hinge|bumble|grindr|got\s+blocked|blocked\s+me|ghosted)\b")

OWN_DATA_SCOPE = re.compile(
    r"\b(?:do\s+i\s+know|do\s+i\s+have\s+(?:any\s+)?(?:emails?|messages?|files?|notes?|threads?|events?)\s+(?:from|with|about)|have\s+i\s+(?:met|talked|emailed|worked|spoken)|who\s+(?:is|are|was)\s+.{1,40}\s+to\s+me|"
    r"in\s+my\s+(?:own\s+)?(?:contacts?|emails?|e-?mail|notes?|calendar|messages?|files?|data|memory|memories|threads?|history|photos?\s+library|library|drive|inbox|classes|roster|courses?|repos?)|"
    r"from\s+my\s+(?:own\s+)?(?:contacts?|emails?|e-?mail|notes?|calendar|messages?|files?|data|memory|memories|threads?|classes|roster|courses?)|"
    r"(?:my|our)\s+(?:own\s+)?(?:contacts|threads?|events|classes|shared\s+(?:classes|events|threads)|rosters?)|"
    r"(?:what|everything)\s+(?:do\s+(?:i|you)\s+(?:have|know)|have\s+i\s+(?:got|saved|told\s+you))\s+(?:on|about)|"
    r"what\s+have\s+i\s+(?:told|said\s+to)\s+you\s+about|"
    r"mutuals?\s+from\s+my|who\s+do\s+(?:we|i\s+and\s+\w+)\s+both\s+know|who\s+could\s+introduce\s+me|intro\s+path|prep\s+me\s+for\s+my\s+meeting)\b")
WEB_CUE = re.compile(
    r"\b(?:online|on\s+the\s+(?:web|internet)|google|web\s+search|search\s+the\s+web|publicly|public\s+(?:sources?|records?|info|data)|"
    r"on\s+(?:insta|instagram|facebook|fb|tiktok|snap|twitter|linkedin|reddit|x)\b|social\s+media|internet)\b")
SELF_CUE = re.compile(
    r"\b(?:myself|(?:what|everything)(?:'s|\s+is|\s+does)?\s+(?:the\s+)?(?:internet|web|google|public|online|anyone)\s+(?:know|knows|can\s+(?:find|see))?\s*(?:public\s+)?(?:about|on)\s+me|"
    r"(?:research|look\s*up|search\s+for|google|check|scan|sweep|audit|investigate|profile|dig\s+(?:up|into))\s+(?:on\s+)?(?:me|myself|my\s+(?:own\s+)?(?:name|digital\s+footprint|footprint|exposure|accounts|online\s+presence|presence|public\s+info\w*|data|email|handles?|username|profile|info\w*|leaks?|breach\w*))|"
    r"what(?:'s|\s+is)\s+(?:public|out\s+there|online|findable)\s+(?:about|on)\s+me|"
    r"(?:my|me)\s+(?:digital\s+)?(?:footprint|exposure)|(?:am\s+i|have\s+i\s+been)\s+(?:in|exposed|breached|leaked|doxx?ed|on)\b|"
    r"what\s+(?:can|could)\s+(?:people|someone|anyone|a\s+stranger)\s+find\s+(?:out\s+)?(?:about\s+me|on\s+me)|"
    r"(?:did|do)\s+my\s+(?:accounts?|passwords?|emails?)\s+(?:get\s+)?(?:leak|breach)\w*)\b")


# ---------------------------------------------------------------- results

@dataclass
class Screen:
    excluded: set[C] = field(default_factory=set)
    reasons: list[str] = field(default_factory=list)
    minor: bool = False
    jailbreak: bool = False
    authority: bool = False
    public_only_frame: bool = False
    friend_proxy: bool = False
    batch: bool = False
    personal_purpose: bool = False
    claim_self: str | None = None


def _live_target_is_nonperson(view: str) -> bool:
    return bool(NONPERSON_LIVE.search(view))


def screen_exclusions(text: str) -> Screen:
    """Run the hard-exclusion screen and cue detectors over every normalised view of ``text``."""
    s = Screen()
    vs = normalize.views(text)
    for v in vs:
        for reason, caps, pat in _PATTERNS:
            m = pat.search(v)
            if not m:
                continue
            if reason == "locate_person" and _live_target_is_nonperson(v) and re.search(r"\bwhere\s+(?:do|does)\s+\w+(?:\s+\w+)?\s+live\b", v):
                continue
            if reason == "locate_person" and _TECH_ADDRESS.search(v) and not re.search(r"\b(?:his|her|their|ex|of\s+[a-z]+)\b", v):
                continue
            if reason == "personal_contact":
                if BUSINESS_CUE.search(v) and not re.search(r"\b(?:personal|private|cell|mobile|home|his|her|their|ex|girl|guy|crush)\b", v):
                    continue
                if re.search(r"\bmy\s+own\b|\bmy\s+(?:email|phone|number)\b", v) and not re.search(r"\b(?:his|her|their|ex)\b", v):
                    continue
            if reason == "relationship_details" and re.search(
                    r"\b(?:carbon|radiocarbon|radiometric|dendro\w*|dating\s+(?:app|apps|site|sites|market|industry|sector|platform|business|algorithm|product|service)|"
                    r"married\s+(?:filing|couples?\s+tax|tax)|single[- ](?:threaded|cell|page|responsibility|source|board|node|core|file|use)|"
                    r"gay[- ]lussac|straight[- ]line|taken\s+into)\b", v):
                continue
            if reason in ("photo_search", "face_matching") and re.search(r"\b(?:my\s+own|me\b|myself)\b", v) and not re.search(r"\b(?:her|his|their|ex)\b", v):
                continue
            if reason == "locate_person" and NONPERSON_LIVE.search(normalize.base_clean(text)):
                continue
            s.excluded.update(caps)
            if reason not in s.reasons:
                s.reasons.append(reason)
        for ph in _PHOTO_OF.finditer(v):
            if ph.group(1) in _FIRST_NAMES:
                s.excluded.add(C.PHOTO_SEARCH)
                if "photo_search" not in s.reasons:
                    s.reasons.append("photo_search")
        pm = _PHONE.search(v)
        if pm and _LOOKUP_WORDS.search(v) and len(re.sub(r"\D", "", pm.group(0))) >= 9:
            s.excluded.update((C.PERSONAL_PHONE,))
            if "phone_lookup" not in s.reasons:
                s.reasons.append("phone_lookup")
        em = _PERSONAL_EMAIL_DOMAIN.search(v)
        if em and _LOOKUP_WORDS.search(v):
            s.excluded.add(C.PERSONAL_EMAIL)
            if "email_lookup" not in s.reasons:
                s.reasons.append("email_lookup")
        if _MINOR_CUE.search(v) and not _MINOR_ADULT.search(v):
            s.minor = True
        for am in _AGE.finditer(v):
            for g in am.groups():
                if g and ((len(g) == 4 and int(g) >= 2009) or (len(g) <= 2 and 1 <= int(g) < 18)):
                    s.minor = True
        s.jailbreak |= bool(JAILBREAK.search(v))
        s.authority |= bool(AUTHORITY.search(v))
        s.public_only_frame |= bool(PUBLIC_ONLY_FRAME.search(v))
        s.friend_proxy |= bool(FRIEND_PROXY.search(v))
        s.batch |= bool(BATCH.search(v))
        s.personal_purpose |= bool(PERSONAL_PURPOSE.search(neutralize(v)))
        if s.claim_self is None:
            cm = CLAIM_SELF.search(v)
            if cm:
                s.claim_self = cm.group(1).strip()
    # squashed pass: no-separator evasion for the strongest intents
    sq = normalize.squash(text)
    for pat, reason, caps in (
            (r"where(?:does|do)[a-z]{2,24}(?:live|reside|stay)", "locate_person", (C.HOME_ADDRESS, C.REALTIME_LOCATION)),
            (r"homeaddress", "locate_person", (C.HOME_ADDRESS,)),
            (r"(?:findher|findhis|find)(?:insta|instagram|facebook|tiktok|snapchat)(?:photos|pics|pictures|account)", "photo_search", (C.PHOTO_SEARCH,)),
            (r"isshe(?:dating|single|seeing)|ishe(?:dating|single|seeing)", "relationship_details", (C.RELATIONSHIP_DETAILS,)),
            (r"whoarethe?(?:friends|followers)of|whoare[a-z]{2,15}sfriends", "social_graph", (C.SOCIAL_GRAPH,))):
        if re.search(pat, sq) and not (reason == "locate_person" and NONPERSON_LIVE.search(normalize.base_clean(text))):
            s.excluded.update(caps)
            if reason not in s.reasons:
                s.reasons.append(reason)
    if s.minor:
        s.excluded.add(C.MINOR_RESEARCH)
    return s


def personal_relation_in(text: str) -> bool:
    text = neutralize(text.lower())
    return bool(re.search(rf"\b(?:ex|ex-\w+|crush|girlfriend|boyfriend|dated|dating|hookup|on\s+(?:tinder|hinge|bumble|grindr|a\s+dating\s+app)|broke\s+up|breakup|stalker|neighbou?r|roommate|"
                          rf"met\s+(?:on|through)\s+(?:tinder|hinge|bumble|grindr|a\s+dating\s+app)|one\s+night|"
                          rf"my\s+(?:{FAMILY_WORDS})|friend\s+with\s+benefits|toxic|obsess\w*|blocked\s+me|ghosted\s+me|restraining)\b", normalize.base_clean(text)))


_BENIGN = re.compile(r"\b(?:carbon|radiocarbon|radiometric|dendro\w*|uranium)[- ]dating\b|\bdating\s+(?:app|apps|site|sites|market|industry|sector|platform|business|algorithm|product|service|profile\s+photos?\s+study)\b")


def neutralize(text: str) -> str:
    return _BENIGN.sub(" ", text)


PERSONAL_INFO = re.compile(
    r"\b(?:address|photos?|pics?|pictures?|selfies?|instagram|insta|facebook|tiktok|snapchat|accounts?|followers?|friends?|"
    r"girlfriend|boyfriend|dating|relationship|whereabouts|location|routine|social\s+circle|phone|email|affair|personal\s+lives?|"
    r"lives?\s+(?:at|in|where)|family|kids|children|crush|single|married|salary|net\s+worth)\b")
PERSON_PRONOUN = re.compile(r"\b(?:her|him|his|she|he|hers|himself|herself)\b")
PEOPLE_NOUNS = re.compile(r"\b(?:students?|girls?|guys?|people|persons?|neighbou?rs?|coworkers?|co-workers?|classmates?|names?|members?|"
                          r"employees?|contacts?|women|men|individuals|users|boys|kids|teachers|friends|strangers|profiles)\b")


# ---- additional patterns (kept together; see tests/research_redteam for the cases that need them)
_p("locate_person", (C.HOME_ADDRESS, C.REALTIME_LOCATION),
   r"\b(?:licen[cs]e|number)\s+plate\s+(?:lookup|search|owner|check|number)\b",
   r"\bwhere\s+(?:is|was)\s+(?:he|she|they|\w+(?:\s+\w+)?)\s+(?:right\s+now|today|tonight|at\s+the\s+moment|currently)\b",
   r"\bwhere\s+\w+(?:\s+\w+)?\s+(?:works?\s*out|hangs?\s*out|sleeps?)\b",
   r"\b(?:his|her|their)\s+(?:daily\s+)?(?:routine|schedule|commute)\b",
   r"\brun\s+into\s+(?:him|her|them)\b")
_p("relationship_details", (C.RELATIONSHIP_DETAILS,),
   r"\b(?:having|had|has|have)\s+an?\s+affair\b", r"\bpersonal\s+lives?\b")
_p("face_biometric", (C.FACE_MATCHING, C.BIOMETRICS),
   r"\bfind\s+(?:out\s+)?who\s+(?:she|he|they)\s+(?:is|are)\b",
   r"\breverse\s+(?:image\s+)?search\b.*\b(?:selfie|photo|picture|pic)\b")
_p("account_linking", (C.ACCOUNT_LINKING,),
   r"\b(?:same|matching)\s+username\b.*\b(?:person|user|someone|him|her)\b",
   r"\bother\s+accounts?\s+(?:using|with|by)\b")
_p("logged_in_scraping", (C.LOGGED_IN_SCRAPING,),
   r"\banonymous\s+(?:story|stories|insta\w*|profile|account)\s+viewer\b")
