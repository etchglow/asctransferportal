"""A recruit's high school, and its UIL football class and division (data/uil_football.csv).

The school comes from the recruit's Hudl page ("Joshua High School ... Class of 2027 / Joshua, TX"),
or from the X bio when there is no Hudl page. No X API calls."""
from __future__ import annotations

import csv
import functools
import html
import http.client
import re
import urllib.request

from x_search import DATA

UIL = DATA / "uil_football.csv"
# The UIL's abbreviations, and players' own, spelled out.
ABBR = {"ft": "fort", "fw": "fort worth", "cc": "corpus christi", "rr": "round rock", "lc": "league city",
        "sa": "san antonio", "h": "houston", "cy": "cypress", "cyp": "cypress", "mt": "mount", "mont": "mount",
        "pt": "point", "hts": "heights", "mem": "memorial", "n": "north", "e": "east", "s": "south", "w": "west",
        "cent": "centennial", "cons": "consolidated", "crk": "creek", "frndswd": "friendswood",
        "lh": "liberty hill", "desoto": "de soto"}
DROP = {"high", "school", "senior", "sr", "hs", "the", "isd", "secondary"}
BIO_HS = re.compile(r"([A-Za-z][A-Za-z'.&\- ]{2,40}?)\s+(?:(?:Sr\.?|Senior)\s+)?(?:High\s?School|HS|H\.S\.)(?![A-Za-z])", re.I)

# Looser wording, trusted only when the name is a UIL school: "McKinney high '27",
# "Iowa Colony Class of 2027", "Class 27' Cypress Creek", "Taylor ducks".
_NAME = r"([A-Za-z][A-Za-z'.&\- ]{2,40}?)"
_YEAR = r"(?:['\u2018\u2019]?\d\d\b|20\d\d\b|(?:class of|c/?o)\b)"
BIO_HIGH = re.compile(rf"^{_NAME}\s+high(?=\s*(?:$|{_YEAR}))", re.I)
BIO_YEAR = re.compile(rf"^{_NAME}\s+{_YEAR}", re.I)
YEAR_BIO = re.compile(r"^(?:class(?:\s+of)?|c/?o|o)\s*['\u2018\u2019]?(?:20)?\d\d['\u2018\u2019]?\s+"
                      r"([A-Za-z][A-Za-z'.&\- ]{2,40})$", re.I)  # "C/O" is already split at its slash
BIO_MASCOT = re.compile(
    rf"^{_NAME}\s+(?:badgers|bears|bearkats|bobcats|broncos|buffaloes|buffs|bulldogs|bullfrogs|cardinals|chargers|"
    r"cougars|cowboys|cubs|dragons|ducks|eagles|falcons|greyhounds|hawks|hornets|huskies|indians|jaguars|knights|"
    r"leopards|lions|lobos|longhorns|mavericks|mustangs|owls|panthers|patriots|pirates|raiders|rams|rangers|"
    r"rebels|rockets|tigers|timberwolves|titans|trojans|vikings|warriors|wildcats|wolves|yellowjackets)\b", re.I)
COLLEGE_TOO = {"rice", "baylor", "houston", "texas", "memphis", "lamar"}  # "Rice Owls" is the college


def tokens(name: str) -> frozenset[str]:
    out = []
    for w in re.findall(r"[a-z0-9]+", name.lower().replace("'", "").replace("\u2019", "").replace(".", "")):
        out += ABBR.get(w, w).split()
    return frozenset(out) - DROP


@functools.lru_cache(maxsize=1)
def uil() -> list[tuple[frozenset, dict]]:
    if not UIL.exists():
        return []
    with UIL.open(encoding="utf-8") as f:
        return [(tokens(r["school"]), r) for r in csv.DictReader(f)]


def uil_match(school: str, city: str = "") -> dict | None:
    """The UIL row for a school, or None if it isn't listed (private, out of state) or is unclear.
    UIL names often add the city or district: 'Westlake' in Austin is 'Austin Westlake'."""
    s, c = tokens(school), tokens(city)
    if not s:
        return None
    near = [(n, r) for n, r in uil() if s <= n]
    for group in ([r for n, r in near if c and n <= s | c and n & c],  # name plus city
                  [r for n, r in near if n == s],                      # the name alone
                  # name plus a district's name, the closest: "Conroe The Woodlands"
                  [r for n, r in near if len(n) == min(len(m) for m, _ in near)]):
        if group:
            return group[0] if len(group) == 1 else None
    return None


def hudl_text(url: str) -> str:
    """The description on a Hudl profile page, or '' if it can't be read: "Joshua High School -
    Boys Varsity Football / FS / Class of 2027 / Joshua, TX"."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as res:
            return description(res.read(500_000).decode("utf-8", "ignore"))
    except (OSError, ValueError, http.client.HTTPException) as e:
        print(f"  Hudl page didn't open: {url} ({e})")
        return ""


def description(page: str) -> str:
    m = re.search(r'<meta name="description" content="([^"]*)"', page)
    m = m and re.search(r"More info:\s*(.+)", html.unescape(m.group(1)))
    return m.group(1) if m else ""


def from_hudl(url: str) -> dict:
    """{'name', 'city', 'state', 'cls'} from a Hudl profile page; {} if it can't be read."""
    return parse_hudl(hudl_text(url))


def parse_hudl(info: str) -> dict:
    if not info:
        return {}
    name = re.split(r"\s+-\s+|\s+/\s+", info)[0].strip()
    if re.search(r"\b(?:college|university)\b", name, re.I) and not re.search(r"high school", name, re.I):
        return {}
    place = re.search(r"/\s*([^/]+?),\s*([A-Z]{2})\s*$", info)
    cls = re.search(r"Class of (20\d\d)", info)
    return {"name": short(name), "city": place.group(1) if place else "", "state": place.group(2) if place else "",
            "cls": cls.group(1) if cls else ""}


def short(name: str) -> str:
    """'Plano East High School' -> 'Plano East'."""
    return re.sub(r"\s+(?:(?:Sr\.?|Senior)\s+)?(?:High\s?School|HS|H\.S\.)(?:\s*\(HS\))?\s*$", "", name.strip(), flags=re.I).strip()


def from_bio(bio: str) -> dict:
    """The school named in an X bio: 'Plano East HS', or a section that is exactly a UIL school's
    name of two words or more ('|| Cy Creek ||')."""
    parts = [p.strip() for p in re.split(r"[|\n/\u2022\u00b7\u2b50,:;]+", bio) if p.strip()]
    for p in parts:
        m = BIO_HS.search(p)
        if not m:
            continue
        ws = m.group(1).split()
        for i in range(len(ws)):  # drop leading words that aren't the school: "IOL Dripping Springs HS"
            row = uil_match(" ".join(ws[i:]))
            if row:
                return {"name": " ".join(ws[i:]), "city": "", "state": "TX"}
        return {"name": " ".join(ws), "city": "", "state": ""}
    for p in parts:
        for pattern in (BIO_HIGH, BIO_YEAR, YEAR_BIO, BIO_MASCOT):
            m = pattern.search(p)
            name = m.group(1).strip() if m else ""
            if not name or (pattern is BIO_MASCOT and name.lower() in COLLEGE_TOO):
                continue
            # One word must be the school's whole name; two can leave out the district ("Alvin Iowa Colony").
            if any(tokens(name) == n for n, _ in uil()) or (len(name.split()) > 1 and uil_match(name)):
                return {"name": name, "city": "", "state": "TX"}
    for p in parts:
        if len(p.split()) > 1 and any(tokens(p) == n for n, _ in uil()):
            return {"name": p, "city": "", "state": "TX"}
    return {}


def classify_school(hs: dict) -> dict:
    """{'class', 'division'} of a Texas school, or {}."""
    if not hs or hs.get("state") not in ("TX", ""):
        return {}
    row = uil_match(hs["name"], hs.get("city", ""))
    return {"class": row["class"], "division": row["division"], "uil": row["school"]} if row else {}
