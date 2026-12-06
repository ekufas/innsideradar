"""Tolking av innsidemeldinger (fritekst, norsk eller engelsk).

Newsweb har ingen strukturerte felter for selve handelen – antall, kurs,
beholdning og rolle står i fritekst. Parseren under dekker de vanligste
malene. Det som ikke treffes kan sendes til Claude (se llm_parser.py).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, asdict

# --------------------------------------------------------------------------
# Tall
# --------------------------------------------------------------------------
_SEP = r"[ \u00a0\u202f.,'’]"
SHARES = r"\d{1,3}(?:" + _SEP + r"\d{3})+(?!\d)|\d+"
PRICE = r"\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)*"


def _clean(s: str) -> str:
    return re.sub(r"[\s\u00a0\u202f'’]", "", s).rstrip(".,")


def parse_shares(s: str) -> float | None:
    s = _clean(s).replace(",", "").replace(".", "")
    try:
        v = float(s)
    except ValueError:
        return None
    return v if v > 0 else None


def parse_amount(s: str) -> float | None:
    """Totalbeløp i NOK (kan være store tall, desimaler ignoreres)."""
    s = re.sub(r"[.,]\d{1,2}$", "", _clean(s))
    return parse_shares(s)


def parse_price(s: str) -> float | None:
    """Kurs med både norsk (1.234,56) og engelsk (1,234.56) tallformat."""
    s = _clean(s)
    if not s:
        return None
    if "." in s and "," in s:
        if s.rfind(".") > s.rfind(","):
            s = s.replace(",", "")
        else:
            s = s.replace(".", "").replace(",", ".")
    elif "," in s:
        head, tail = s.rsplit(",", 1)
        if s.count(",") > 1:
            s = s.replace(",", "")
        elif len(tail) == 3 and len(head) <= 3 and float(head or 0) >= 1:
            # Tvetydig: "1,234". Tolkes som tusenskille hvis det gir en plausibel kurs.
            s = s.replace(",", "")
        else:
            s = s.replace(",", ".")
    elif s.count(".") > 1:
        s = s.replace(".", "")
    try:
        v = float(s)
    except ValueError:
        return None
    return v if 0 < v < 100_000 else None


# --------------------------------------------------------------------------
# Handler
# --------------------------------------------------------------------------
_CUR = r"NOK|kr\.?|kroner|DKK|SEK|EUR|USD|GBP|GBp|ISK|CHF|€|\$|£"
_CUR_AFTER = r"NOK|kr\b|kroner|DKK|SEK|EUR|USD|GBP|GBp|ISK|CHF|pence|øre|€"
_PRICE_TAIL = (
    r"(?:(?P<c1>" + _CUR + r")\s*(?P<p1>" + PRICE + r")"
    r"|(?P<p2>" + PRICE + r")\s*(?P<c2>" + _CUR_AFTER + r"))"
)
# Grove valutakurser til NOK – brukes bare til å vurdere beløpets størrelse
FX_TO_NOK = {"NOK": 1.0, "KR": 1.0, "KRONER": 1.0, "DKK": 1.6, "SEK": 1.0, "EUR": 11.7,
             "€": 11.7, "USD": 10.8, "$": 10.8, "GBP": 14.3, "£": 14.3, "GBP_PENCE": 0.143,
             "ISK": 0.08, "CHF": 12.5, "ØRE": 0.01}


def _fx(cur: str | None) -> float:
    if not cur:
        return 1.0
    c = cur.strip(".").upper()
    if cur in ("GBp", "pence"):
        return FX_TO_NOK["GBP_PENCE"]
    return FX_TO_NOK.get(c, 1.0)

_EN_VERBS = (r"bought|purchased|acquired|sold|disposed\s+of|subscribed\s+(?:for|to)|"
             r"been\s+allocated|been\s+allotted|received|exercised")
_NO_VERBS = r"kjøpt|kjøpte|ervervet|ervervede|solgt|solgte|avhendet|tegnet|tildelt|mottatt|innløst"

EN_TRADE = re.compile(
    r"\b(?P<verb>" + _EN_VERBS + r")\s+(?:today\s+|yesterday\s+)?(?:another\s+|an\s+additional\s+|additional\s+)?"
    r"(?:a\s+total\s+of\s+|in\s+total\s+|an\s+aggregate\s+of\s+|aggregate\s+)?"
    r"(?P<shares>" + SHARES + r")\s+(?P<mid>[^.;]{0,160}?)"
    r"\b(?P<prep>at|for)\s+(?:an?\s+|the\s+)?(?P<total>total\s+(?:amount|consideration|value|price)\s+of\s+)?"
    r"(?:volume[- ]weighted\s+)?(?:average\s+)?(?:share\s+|subscription\s+|purchase\s+|sale\s+|sales\s+)?"
    r"(?:price\s+)?(?:of\s+)?(?:per\s+(?:share|certificate)\s+of\s+)?" + _PRICE_TAIL,
    re.I,
)

NO_TRADE = re.compile(
    r"\b(?P<verb>" + _NO_VERBS + r")\s+(?:i\s+dag\s+|i\s+går\s+)?(?:ytterligere\s+)?(?:totalt\s+|til\s+sammen\s+|i\s+alt\s+)?"
    r"(?P<shares>" + SHARES + r")\s+(?P<mid>[^.;]{0,160}?)"
    r"(?:\b(?P<prep>til|for|med)\b|(?P<prep2>[àá]))\s+(?:en\s+)?(?P<total>(?:total|samlet)\s*(?:sum|beløp|vederlag)\s+(?:på\s+|av\s+)?)?"
    r"(?:gjennomsnittlig\s+|gj\.?\s*snittlig\s+|gjennomsnitts|snitt)?(?:aksjekurs|tegningskurs|kurs|pris)?\s*(?:på\s+|av\s+)?"
    r"(?:" + _PRICE_TAIL + r"|(?<=kurs )(?P<p3>" + PRICE + r")(?!\s*%)|(?<=kurs på )(?P<p4>" + PRICE + r")(?!\s*%))",
    re.I,
)

# Passiv form / tall først: "10 000 aksjer ble kjøpt til ..."
SHARES_FIRST = re.compile(
    r"(?P<shares>" + SHARES + r")\s+(?:aksjer|egenkapitalbevis|EK-bevis|shares|equity\s+certificates)\b"
    r"(?P<mid>[^.;]{0,100}?)\b(?P<verb>" + _NO_VERBS + r"|" + _EN_VERBS + r"|purchased|bought)\b"
    r"[^.;]{0,80}?\b(?P<prep>til|at|for|à|á)\b\s+(?:en\s+)?(?:gjennomsnittlig\s+|average\s+)?"
    r"(?:kurs|pris|price)?\s*(?:på\s+|of\s+)?" + _PRICE_TAIL,
    re.I,
)

# Kun antall (kurs står i vedlegget) – kursen hentes senere fra sluttkurs samme dag
SHARES_ONLY = re.compile(
    r"\b(?P<verb>bought|purchased|acquired|sold|kjøpt|kjøpte|ervervet|solgt|solgte)\s+"
    r"(?:a\s+total\s+of\s+|in\s+total\s+|totalt\s+|til\s+sammen\s+)?(?P<shares>" + SHARES + r")\s+"
    r"(?:new\s+|ordinary\s+|nye\s+)?(?:shares|aksjer|egenkapitalbevis|equity\s+certificates|ECCs?|grunnfondsbevis)\b",
    re.I,
)

SELL_VERBS = re.compile(r"sold|disposed|solgt|solgte|avhendet", re.I)
PLACEMENT_VERBS = re.compile(r"subscribed|tegnet", re.I)
PROGRAM_VERBS = re.compile(r"allocated|allotted|received|exercised|tildelt|mottatt|innløst", re.I)
_PER_SHARE = re.compile(r"^\s*(?:NOK|kr\.?|kroner)?\s*(?:per|pr\.?)\s+(?:share|aksje|certificate|egenkapitalbevis)", re.I)

# --------------------------------------------------------------------------
# Beholdning etter handelen
# --------------------------------------------------------------------------
HOLDING_PATTERNS = [
    re.compile(r"(?:holding|holds|shareholding|ownership|owns)[^.;]{0,120}?\b(?:after|following)\b"
               r"[^.;]{0,60}?\b(?:is|are|of|amounts?\s+to|totals?)\s+(?:a\s+total\s+of\s+)?(" + SHARES + r")", re.I),
    re.compile(r"\b(?:after|following)\s+(?:the|this|these|such)\s+transactions?[^.;]{0,120}?"
               r"\b(?:holds?|owns?|controls?|has|have)\s+(?:[^\d\s.;]+\s+){0,4}?(" + SHARES + r")", re.I),
    re.compile(r"\bnew\s+(?:share)?holding[^.;]{0,80}?\b(?:is|are|of|amounts?\s+to|totals?)\s+(?:a\s+total\s+of\s+)?(" + SHARES + r")", re.I),
    re.compile(r"\bny\s+beholdning[^.;]{0,80}?\b(?:er|utgjør|blir)\s+(?:totalt\s+)?(" + SHARES + r")", re.I),
    re.compile(r"\bnow\s+(?:holds?|owns?|controls?)\s+(?:a\s+total\s+of\s+|in\s+total\s+)?(" + SHARES + r")", re.I),
    re.compile(r"beholdning[^.;]{0,60}?\better\b[^.;]{0,60}?\b(?:er|utgjør|blir|på)\s+(?:totalt\s+)?(" + SHARES + r")", re.I),
    re.compile(r"\better\s+(?:denne\s+|disse\s+)?(?:transaksjonen|transaksjonene|handelen|kjøpet|salget|dette|tegningen)[^.;]{0,120}?"
               r"\b(?:eier|eide|har|kontrollerer|innehar)\s+(?:[^\d\s.;]+\s+){0,4}?(?:totalt\s+|til\s+sammen\s+|samlet\s+)?(" + SHARES + r")", re.I),
    re.compile(r"\b(?:eier|kontrollerer|innehar)\s+(?:\w+\s+)?(?:nå|etter\s+dette)\s+(?:totalt\s+|til\s+sammen\s+)?(" + SHARES + r")", re.I),
]

# --------------------------------------------------------------------------
# Rolle (første treff i teksten vinner – subjektet står nesten alltid først)
# --------------------------------------------------------------------------
ROLE_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("EMPLOYEE_REP", re.compile(r"employee[- ](?:elected|representative)|employees'\s+representative|"
                                r"ansattvalgt|ansattrepresentant|ansattes\s+representant", re.I)),
    ("CEO", re.compile(r"chief\s+executive\s+officer|\bCEO\b|managing\s+director|"
                       r"administrerende\s+direktør|adm\.\s*dir|konsernsjef|daglig\s+leder|\bkonsernleder\b", re.I)),
    ("CFO", re.compile(r"chief\s+financial\s+officer|\bCFO\b|finansdirektør|økonomidirektør", re.I)),
    ("CHAIR", re.compile(r"chair(?:man|person|woman)?\s+of\s+the\s+board|board\s+chair|\bchairman\b|"
                         r"styreleder|styrets\s+leder|styreformann", re.I)),
    ("BOARD", re.compile(r"vice\s+chair(?:man|person|woman)?|deputy\s+chair(?:man|person)?|styrets\s+nestleder|board\s+member|member\s+of\s+the\s+board|board\s+director|non-executive\s+director|"
                         r"deputy\s+(?:board\s+)?member|styremedlem|medlem\s+av\s+styret|varamedlem|nestleder\s+i\s+styret", re.I)),
    ("EXEC", re.compile(r"chief\s+\w+\s+officer|\bC[OTIMHRSL]O\b|executive\s+vice\s+president|\bEVP\b|\bSVP\b|"
                        r"senior\s+vice\s+president|group\s+management|executive\s+management|management\s+team|"
                        r"konsernledelse|ledergruppe|ledelsen|\bdirector\b|\bdirektør\b|\bCOO\b", re.I)),
]
ROLE_RANK = {"CEO": 7, "CFO": 6, "CHAIR": 5, "BOARD": 4, "EXEC": 3, "OTHER": 2, "EMPLOYEE_REP": 1}

RELATED = re.compile(r"closely\s+associated|close\s+associate|related\s+part|nærstående|"
                     r"controlled\s+by|kontrollert\s+av|deleid\s+av|wholly[- ]owned|heleid|"
                     r"owned\s+by|eid\s+av|selskap\s+som\s+er\s+(?:eid|kontrollert)", re.I)

# --------------------------------------------------------------------------
# Type handel – det som IKKE er et frivillig kjøp i markedet
# --------------------------------------------------------------------------
PROGRAM = re.compile(
    r"share\s+(?:purchase|saving|savings|matching|incentive|bonus)\s+(?:program|programme|plan|scheme)|"
    r"employee\s+share|\bLTI\b|\bLTIP\b|long[- ]term\s+incentive|incentive\s+(?:program|programme|plan|scheme)|"
    r"\bRSUs?\b|\bPSUs?\b|restricted\s+(?:stock|share)|performance\s+shares?|matching\s+shares?|"
    r"exercise\s+of\s+(?:share\s+)?options|options?\s+(?:were|was|has\s+been|have\s+been)\s+exercised|"
    r"remuneration|board\s+fee|director'?s?\s+fee|part\s+of\s+(?:the|his|her)\s+(?:compensation|salary|fee)|"
    r"to\s+cover\s+(?:the\s+)?tax|tax\s+liabilit|dividend\s+reinvestment|scrip\s+dividend|"
    r"aksjespare|aksjesparing|aksjekjøpsprogram|aksjeprogram|aksjeincentiv|incentivprogram|"
    r"opsjonsprogram|innløsning\s+av\s+opsjoner|opsjoner\s+(?:er|ble)\s+innløst|styrehonorar|"
    r"godtgjørelse|honorar|bonusaksjer|bonus\s+i\s+aksjer|for\s+å\s+dekke\s+skatt|utbytte\s+i\s+aksjer",
    re.I,
)
PLACEMENT = re.compile(
    r"private\s+placement|rights\s+issue|subsequent\s+(?:offering|repair)|repair\s+offering|"
    r"\boffering\b|\bIPO\b|share\s+issue|capital\s+increase|subscribed|"
    r"rettet\s+emisjon|emisjon|fortrinnsrett|reparasjonsemisjon|kapitalforhøyelse|tegnet|tegning\s+av",
    re.I,
)
OTHER = re.compile(
    r"\bgift\b|\bgave\b|\barv\b|inherit|share\s+lending|securities\s+lending|aksjelån|"
    r"lån\s+av\s+aksjer|pledge|pantsett|\bpant\b|intra-?group|internal\s+transfer|"
    r"transfer(?:red)?\s+(?:of\s+)?(?:shares\s+)?(?:between|to\s+(?:his|her|a)\s+(?:wholly|company|holding))|"
    r"overføring\s+(?:av\s+aksjer\s+)?(?:mellom|til\s+(?:sitt|eget|hel))|omorganisering|"
    r"\bswap\b|total\s+return|forward\s+contract|terminkontrakt|\bTRS\b",
    re.I,
)

# --------------------------------------------------------------------------
# Navn
# --------------------------------------------------------------------------
_CAP = r"[A-ZÆØÅÄÖÜÉ][a-zæøåäöüéèáA-ZÆØÅÄÖÜÉ'\-]+"
NAME = _CAP + r"(?:[ \u00a0]+(?:" + _CAP + r"\.?|[A-ZÆØÅ]\.|von|van|de|af|der|la|le))" r"{1,4}"
_NAME_STOP = {"ASA", "AS", "AB", "ASA's", "Ltd", "Limited", "Oslo", "Børs", "Euronext", "Group",
              "Holding", "Holdings", "Invest", "Capital", "Primary", "Insider", "Board", "Chief",
              "Officer", "Executive", "Financial", "The", "This", "Mandatory", "Notification",
              "Meldepliktig", "Handel", "Primærinnsider", "Ltd.", "Inc", "Inc.", "Bank", "Sparebank",
              "SpareBank", "Management", "Team", "Directors", "Vice", "President", "Nordic",
              "Market", "Abuse", "Regulation", "Securities", "Trading", "Act", "Mr", "Mrs", "Ms", "Dr"}
_ROLE_WORDS = (r"(?i:CEO|CFO|COO|CTO|chief\s+\w+(?:\s+\w+)?|chair(?:man|person)?(?:\s+of\s+the\s+board)?|"
               r"board\s+member|member\s+of|director|primary\s+insider|EVP|SVP|executive|"
               r"styreleder|styremedlem|konsernsjef|administrerende\s+direktør|finansdirektør|"
               r"daglig\s+leder|primærinnsider|direktør|leder|employee|ansattvalgt|"
               r"a\s+close\s+associate|closely\s+associated|nærstående|related)")

NAME_AFTER_RELATED = re.compile(
    r"(?i:closely\s+associated\s+with|close\s+associate\s+of|related\s+party\s+(?:to|of)|"
    r"nærstående\s+(?:til|av)|controlled\s+by|kontrollert\s+av|owned\s+by|eid\s+av)"
    r"[^.;\n]{0,90}?(?P<name>" + NAME + r")")
NAME_THEN_ROLE = re.compile(r"(?P<name>" + NAME + r")\s*,\s*(?:[^,\n]{0,60}?)\b" + _ROLE_WORDS)
ROLE_THEN_NAME = re.compile(
    r"(?i:\bCEO|\bCFO|\bCOO|chair(?:man)?\s+of\s+the\s+board|board\s+member|styreleder|styremedlem|"
    r"konsernsjef|administrerende\s+direktør|finansdirektør|daglig\s+leder|primærinnsider|"
    r"primary\s+insider)(?:\s+(?:i|in|of)\s+\S+(?:\s+ASA)?)?\s+(?P<name>" + NAME + r")")


_COMPANY_SUFFIX = re.compile(r"\s*(?:AS|ASA|A/S|ApS|AB|Ltd\.?|Limited|Inc\.?|GmbH|AG|plc|PLC|SE|Oy|Oyj|LLC|BV|NV|SA|Sarl|"
                             r"Invest|Holding|Holdings|Capital|Eiendom|Group)\b")
_COMPANY_WORDS = {"ASA", "AS", "AB", "ASA's", "Ltd", "Ltd.", "Limited", "Group", "Holding", "Holdings",
                  "Invest", "Capital", "Bank", "Sparebank", "SpareBank", "Inc", "Inc.", "Nordic", "Management"}
_RELATED_KW = re.compile(r"closely\s+associated\s+with|close\s+associates?\s+(?:of|to)|related\s+party\s+(?:to|of)|"
                         r"related\s+to|nærstående\s+(?:til|av|foretak\s+til|selskap\s+til)|controlled\s+by|"
                         r"kontrollert\s+av|deleid\s+av|(?:wholly|fully|solely)\s+owned\s+by|owned\s+by|eid\s+av|heleid\s+av", re.I)
_VERB_STOP = re.compile(r"\b(?:has|have|har|today|i\s+dag|on\s+\d|den\s+\d|bought|purchased|acquired|sold|kjøpt|solgt)\b", re.I)


def _valid_name(name: str) -> bool:
    words = name.replace("\u00a0", " ").split()
    return 2 <= len(words) <= 4 and not any(w.strip(",.") in _NAME_STOP for w in words)


def _name_candidates(segment: str) -> list[str]:
    """Personnavn i rekkefølge. Ord-rekker deles ved stoppord, og selskapsnavn forkastes."""
    out = []
    for m in re.finditer(NAME, segment):
        if _COMPANY_SUFFIX.match(segment, m.end()):
            continue
        run: list[str] = []
        for w in m.group(0).replace("\u00a0", " ").split() + [None]:
            word = w.strip(",.") if w else None
            if word is None or word in _NAME_STOP:
                # Ordrekker som slutter med f.eks. "ASA" eller "Group" er selskapsnavn
                if len(run) >= 2 and word not in _COMPANY_WORDS:
                    cand = " ".join(run[-4:])
                    if _valid_name(cand):
                        out.append(cand)
                run = []
            else:
                run.append(w)
    return out


def extract_name(text: str) -> str | None:
    rel = _RELATED_KW.search(text)
    if rel:
        seg = text[rel.end(): rel.end() + 160]
        stop = _VERB_STOP.search(seg)
        cands = _name_candidates(seg[: stop.start()] if stop else seg)
        if cands:
            return cands[-1]  # personen står nærmest verbet: "... CEO of X ASA, Ola Nordmann, has"
    for pat in (NAME_THEN_ROLE, ROLE_THEN_NAME):
        for m in pat.finditer(text):
            if _COMPANY_SUFFIX.match(text, m.end("name")):
                continue
            cands = _name_candidates(m.group("name"))
            if cands:
                return cands[0]
    return None


def detect_role(text: str) -> str:
    best: tuple[int, str] | None = None
    for role, pat in ROLE_PATTERNS:
        m = pat.search(text)
        if m and (best is None or m.start() < best[0]):
            best = (m.start(), role)
    return best[1] if best else "OTHER"


def detect_kind(text: str, verb: str) -> tuple[str, list[str]]:
    flags = []
    if RELATED.search(text):
        flags.append("nærstående")
    if PROGRAM.search(text) or PROGRAM_VERBS.fullmatch(verb.split()[-1]):
        flags.append("program")
        return "program", flags
    if OTHER.search(text):
        flags.append("ikke-markedshandel")
        return "other", flags
    if PLACEMENT.search(text) or PLACEMENT_VERBS.match(verb):
        flags.append("emisjon")
        return "placement", flags
    return "market", flags


def detect_holding(text: str, shares: float, action: str = "buy") -> float | None:
    for pat in HOLDING_PATTERNS:
        m = pat.search(text)
        if m:
            h = parse_shares(m.group(1))
            if h is None:
                continue
            # Etter et kjøp kan beholdningen ikke være mindre enn kjøpet (da har vi tolket feil)
            if action == "sell" or h >= shares * 0.999:
                return h
    return None


def is_norwegian(text: str) -> bool:
    no = len(re.findall(r"\b(?:aksjer|kjøpt|solgt|har|til|kurs|etter|og|beholdning)\b", text, re.I))
    en = len(re.findall(r"\b(?:shares|bought|sold|has|the|price|after|and|holding)\b", text, re.I))
    return no > en


@dataclass
class ParsedTrade:
    action: str
    shares: float
    price: float
    value: float
    kind: str = "market"
    holding_after: float | None = None
    insider: str | None = None
    role: str = "OTHER"
    flags: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


def _price_from_match(m: re.Match, text: str, shares: float) -> float | None:
    gd = m.groupdict()
    raw = gd.get("p1") or gd.get("p2") or gd.get("p3") or gd.get("p4")
    if not raw:
        return None
    fx = _fx(gd.get("c1") or gd.get("c2"))
    if gd.get("total"):
        total = parse_amount(raw)
        return total * fx / shares if total else None
    p = parse_price(raw)
    if p is None:
        # Tall over maks-kurs etter "for NOK" er nesten alltid et totalbeløp
        total = parse_amount(raw)
        if total and (gd.get("prep") or "").lower() == "for":
            return total * fx / shares
        return None
    tail = text[m.end(): m.end() + 25]
    is_total = False
    prep = (gd.get("prep") or "").lower()
    if prep == "for" and not _PER_SHARE.match(tail):
        # "bought 10,000 shares for NOK 1,250,000" -> totalbeløp
        if p / shares >= 0.01 and p > 5_000:
            is_total = True
    p = p * fx
    return p / shares if is_total else p


def parse_text(text: str) -> list[ParsedTrade]:
    """Finn alle handler i en melding. Tom liste hvis ingen mal treffer."""
    if not text:
        return []
    text = text.replace("\u00a0", " ").replace("\u202f", " ")
    text = re.sub(r"\b(Mr|Mrs|Ms|Dr)\.", r"\1", text)  # punktum i titler bryter setningsregexene
    role = detect_role(text)
    name = extract_name(text)
    patterns = [NO_TRADE, EN_TRADE] if is_norwegian(text) else [EN_TRADE, NO_TRADE]

    found: list[ParsedTrade] = []
    seen = set()
    for pat in patterns + [SHARES_FIRST]:
        if found and pat is SHARES_FIRST:
            break
        for m in pat.finditer(text):
            shares = parse_shares(m.group("shares"))
            if not shares:
                continue
            price = _price_from_match(m, text, shares)
            if not price or not (0 < price < 100_000):
                continue
            verb = re.sub(r"\s+", " ", m.group("verb").lower())
            action = "sell" if SELL_VERBS.search(verb) else "buy"
            key = (action, round(shares), round(price, 2))
            if key in seen:
                continue
            seen.add(key)
            kind, flags = detect_kind(text, verb)
            found.append(ParsedTrade(
                action=action, shares=shares, price=round(price, 4),
                value=round(shares * price, 2), kind=kind,
                holding_after=detect_holding(text, shares, action),
                insider=name, role=role, flags=flags,
            ))
    if not found:
        # Antall uten kurs: kurs = 0 her, fylles inn fra sluttkurs i pipeline
        for m in SHARES_ONLY.finditer(text):
            shares = parse_shares(m.group("shares"))
            if not shares or shares < 10:
                continue
            verb = m.group("verb").lower()
            action = "sell" if SELL_VERBS.search(verb) else "buy"
            kind, flags = detect_kind(text, verb)
            found.append(ParsedTrade(
                action=action, shares=shares, price=0.0, value=0.0, kind=kind,
                holding_after=detect_holding(text, shares, action),
                insider=name, role=role, flags=flags + ["kurs fra børs"],
            ))
            break
    return found
