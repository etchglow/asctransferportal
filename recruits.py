"""Recruits a school offers or signs, found from players' own posts on X (UMHB to start).

Each run:
 1. Searches X (last 7 days) for offer and commitment posts that name the school, its team
    accounts or its coaches: "Blessed to receive an offer from @CruFootball", "Committed to
    UMHB". Graphics are read with OCR when the words don't say which school.
 2. For each new recruit, searches their own posts once for every other offer and any
    commitment (full archive, about two years back), and reads their X bio for position, class
    and school. Uncommitted recruits are rechecked weekly for new offers.
 3. Writes data/recruits.json and docs/recruits.html; --report writes a summary of what's new
    for the daily email.

  py recruits.py                      # daily run (needs X_BEARER_TOKEN)
  py recruits.py --page-only          # rebuild docs/recruits.html from saved data, no API calls
  py recruits.py --dry-run            # print the search query

X bills per post read (about $0.005). --max-posts caps the daily search and --max-research caps
the per-recruit lookups, so a run costs at most (max-posts + max-research) x $0.005.
Coach accounts: list known ones under "coach_x" in schools.json; accounts tagged often next to
the team are learned once recruits from 3 different high schools have tagged them.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import http.client
import datetime as dt
import json
import re
import sys
import time
import urllib.parse
import urllib.request

from colleges import Colleges
from high_school import classify_school, from_bio, from_hudl, hudl_text
from player_updates import MENTION_AFTER, classify, school_in_image
from teammate_scan import find_tesseract, ocr_image, pos_groups
from x_search import DATA, ROOT, call_api, load_aggregators, load_watchlist, redact

RECRUITS = DATA / "recruits.json"
STATE = DATA / "recruit_state.json"
DOCS = ROOT / "docs"
MAX_QUERY = 512
COACH_MIN = 3          # recruits' high schools that must tag a coach before the account is searched
RECHECK_DAYS = 7
RESEARCH_YEARS = 2
TERMS = "(offer OR offered OR committed OR commit OR commitment OR PWO OR (opportunity (blessed OR thankful OR grateful)))"

POST_PARAMS = {
    "tweet.fields": "created_at,author_id,attachments,note_tweet,entities",
    "expansions": "author_id,attachments.media_keys",
    "user.fields": "username,name,description,entities,url",
    "media.fields": "type,url",
}


def today() -> str:
    return dt.date.today().isoformat()


def load_json(path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def save_json(path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def learned_coaches(recruits: dict, team: set[str]) -> set[str]:
    """This school's coaches, from saved offer posts. Recruits tag their high-school coaches too, but
    only a college coach is tagged by recruits from several different high schools."""
    schools: dict[str, set[str]] = {}
    for r in recruits.values():
        hs = (r.get("hs") or {}).get("name", "").lower()
        if hs and (r.get("offer") or {}).get("type") != "commit":
            for h in re.findall(r"@(\w{1,15})", (r.get("offer") or {}).get("text", "")):
                schools.setdefault(h.lower(), set()).add(hs)
    return {h for h, hs in schools.items() if len(hs) >= COACH_MIN and "coach" in h and h not in team}


class School:
    """One recruiting school: its names, team accounts and coach accounts."""

    def __init__(self, s: dict, all_schools: list[dict], recruits: dict) -> None:
        self.id, self.name = s["id"], s["name"]
        self.aliases = list(dict.fromkeys(a for a in s["aliases"] + [s["name"]] if len(a) > 2))
        self.team = [h.lower() for h in s.get("team_x", [])]
        self.coaches = sorted({h.lower() for h in s.get("coach_x", [])} | learned_coaches(recruits, set(self.team)))
        # The football accounts among these; "crusports" covers every sport.
        self.football = {h for h in self.accounts() if not re.search(r"sports|athletic", h)}
        self.alias_re = re.compile(r"(?<![A-Za-z])(?:" + "|".join(
            re.escape(a) for a in sorted(self.aliases, key=len, reverse=True)) + r")(?![A-Za-z])", re.I)
        # Any ASC team account -> school name, for offers that only tag the team.
        self.colleges = Colleges()
        self.asc = [(x["name"], re.compile(r"\b(?:" + "|".join(re.escape(a) for a in [x["name"], *x["aliases"]]) + r")\b", re.I))
                    for x in all_schools]
        self.team_names = {h.lower(): x["name"] for x in all_schools for h in x.get("team_x", [])}

    def accounts(self) -> list[str]:
        return self.team + self.coaches

    def is_me(self, school: str) -> bool:
        """Is this offer/commit school (a name, or an @account) this school?"""
        if not school:
            return False
        if school.startswith("@"):
            return school[1:].lower() in self.accounts()
        return bool(self.alias_re.search(school))

    def mentioned(self, text: str) -> bool:
        return bool(self.alias_re.search(text)) or any(
            f"@{h}" in text.lower() for h in self.accounts())

    def queries(self) -> list[str]:
        """Search queries: names and accounts, split to fit X's 512-character limit."""
        names = [f'"{a}"' if " " in a else a for a in self.aliases] + [f"@{h}" for h in self.accounts()]
        excl = " ".join(f"-from:{h}" for h in self.team)
        out, batch = [], []
        for n in names:
            trial = batch + [n]
            if len(f'{TERMS} ({" OR ".join(trial)}) -is:retweet {excl}') > MAX_QUERY and batch:
                out.append(batch)
                batch = [n]
            else:
                batch = trial
        out.append(batch)
        return [f'{TERMS} ({" OR ".join(b)}) -is:retweet {excl}' for b in out if b]

    def readable(self, name: str) -> bool:
        """Is a name read from a graphic usable? Not "College", "Aust X College" or "Golden Wolves"."""
        if self.school_name(name) != name or name in self.colleges.names.values():
            return True
        words = name.split()
        return len(words) > 1 and all(len(w) > 1 for w in words) and bool(
            re.search(r"\b(?:university|college|state|tech|institute)\b", name, re.I))

    def school_name(self, school: str) -> str:
        """'@CruFootball' -> 'Mary Hardin-Baylor'; other names unchanged."""
        if school.startswith("@"):
            h = school[1:].lower()
            if h in self.team_names:
                return self.team_names[h]
            if h in self.coaches:
                return self.name
        else:
            for name, pattern in self.asc:  # "Y Mcmurry Warhawks", "Howard Payne University"
                if pattern.search(school):
                    return name
        return self.colleges.name(school)


def text_of(t: dict) -> str:
    return (t.get("note_tweet") or {}).get("text") or t.get("text", "")


HUDL_ID = re.compile(r"hudl\.com/(?:athlete/|profile/|video/3/)(\d+)", re.I)


def profile_urls(u: dict) -> list[str]:
    """Links in an X profile (website field, then bio), expanded from t.co."""
    ent = u.get("entities") or {}
    urls = [x.get("expanded_url", "") for part in ("url", "description")
            for x in (ent.get(part) or {}).get("urls", [])]
    # Some bios give only the end of the link: "profile/20381361".
    m = re.search(r"(?<![\w/])/?profile/(\d{6,10})\b", u.get("description", ""))
    return urls + ([f"https://www.hudl.com/profile/{m.group(1)}"] if m else [])


def post_urls(t: dict) -> list[str]:
    parts = [t.get("entities") or {}, (t.get("note_tweet") or {}).get("entities") or {}]
    return [x.get("unwound_url") or x.get("expanded_url", "") for e in parts for x in e.get("urls", [])]


def is_hudl(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host == "hudl.com" or host.endswith(".hudl.com")


def open_hudl(url: str) -> tuple[str, str]:
    """(final address, page title) of a Hudl link; ('', '') if it doesn't open."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as res:
            m = re.search(r"<title[^>]*>(.*?)</title>", res.read(500_000).decode("utf-8", "ignore"), re.S)
            return res.url, html.unescape(m.group(1)).strip() if m else ""
    except (OSError, ValueError, http.client.HTTPException) as e:
        print(f"  Hudl link didn't open: {url} ({e})")
        return "", ""


def photos_of(t: dict, media: dict) -> list[str]:
    return [media[k]["url"] for k in t.get("attachments", {}).get("media_keys", [])
            if k in media and media[k].get("type") == "photo" and media[k].get("url")][:4]


def search(query: str, budget: int, params: dict, endpoint: str = "recent"):
    """Every page of one search while the post budget lasts. Yields (post, author, media)."""
    token = None
    while budget > 0:
        p = {**POST_PARAMS, **params, "query": query, "max_results": max(10, min(100, budget))}
        if token:
            p["next_token"] = token
        res = call_api(f"tweets/search/{endpoint}", p)
        inc = res.get("includes", {})
        users = {u["id"]: u for u in inc.get("users", [])}
        media = {m["media_key"]: m for m in inc.get("media", [])}
        data = res.get("data", [])
        for t in data:
            yield t, users.get(t["author_id"], {}), media
        budget -= len(data)
        token = res.get("meta", {}).get("next_token")
        if not token or not data:
            return
        if endpoint == "all":
            time.sleep(1.1)  # full-archive search allows about one request per second


# Posts about someone else's offer ("Congrats @kid on the offer from UMHB!").
NOT_SELF = re.compile(r"\bcongrat|\bshout ?out\b|\bproud of\b|\bwelcome (?:to|the)\b|\bhuge for\b", re.I)
COACH_BIO = re.compile(r"\b(?:coach|coordinator|recruiting|athletic director|AD at|scout)\b", re.I)

# Promoters, scouting services and media that announce other people's offers.
PROMO_BIO = re.compile(r"\b(?:promotions?|evaluations?|prospects|scouting|recruits|exposure|media|"
                       r"news|coverage|rankings|analyst|reporter|photograph\w*)\b", re.I)
FIRST_PERSON = re.compile(r"\b(?:I|I[\u2019']?(?:m|ve)|my|me|blessed|honou?red|thankful|grateful|humbled|excited)\b|#?agtg", re.I)
# "ATH Colten Smith from Lexington HS (TX) received an offer": news about a named player.
THIRD_PERSON = re.compile(r"\b([A-Z][\w\u2019'.-]+ [A-Z][\w\u2019'.-]+)(?:,? (?:\([^)\n]*\)|(?:from|of|out of|at) [^!\n]{1,60}?))?"
                          r" (?:has |have |just |also |officially )*(?:received?s?|earn(?:s|ed)|pick(?:s|ed) up|land(?:s|ed)|"
                          r"gets|got|commit(?:s|ted))\b")


def about_someone_else(text: str, name: str, bio: str) -> bool:
    """True for a post announcing another player's offer, not the author's own. A promoter-style
    bio only counts without a class year, since recruits' bios can say "media" or "prospects" too."""
    if FIRST_PERSON.search(text):
        return bool(PROMO_BIO.search(bio) and not BIO_CLASS.search(bio))
    m = THIRD_PERSON.search(text)
    if m and not set(m.group(1).lower().split()) & set(name.lower().split()):
        return True
    return bool(PROMO_BIO.search(bio) and not BIO_CLASS.search(bio))


BIO_CLASS = re.compile(r"(?:class(?: of)?|c/o|co)\s*'?\s*(?:20)?(2\d)\b|(?<!\d)'(2\d)\b|\b(20[23]\d)\b(?!\s*-)", re.I)


def bio_facts(bio: str, name: str = "") -> dict:
    """Position group(s) and recruiting class from an X bio ('6'2 WR/DB | Class of 2027'), plus
    positions in the display name ('Sam Hill LB | DE'): capitals only, so "De Andre" isn't a DE."""
    m = BIO_CLASS.search(bio or "")
    cls = ""
    if m:
        y = next(g for g in m.groups() if g)
        cls = y if len(y) == 4 else "20" + y
    groups = sorted(pos_groups(bio or "") | pos_groups(" ".join(re.findall(r"\b[A-Z]{2,4}\b", name or ""))))
    return {"cls": cls, "pos": "/".join(groups)}


# A college player moving schools, by their bio: "D2 LB | TRANSFER PORTAL", "Transfer DT/NT".
TRANSFER = re.compile(r"\btransfer\b|\bjuco\b", re.I)

# Sports other than football. The first part also matches inside handles: "@CruSoftball".
OTHER_SPORT = re.compile(r"softball|baseball|volleyball|basketball|hoops|soccer|lacrosse|tennis|golf|wrestl|cheer|"
                         r"swimming|gymnast|bowling|cross ?country|\btrack\b|\bacro\b|\b(?:MIF|INF|RHP|LHP|[123]B)\b", re.I)
FOOTBALL = re.compile(r"(?i:football)|(?:FB|Fb)\b|\U0001F3C8")


def post_sport(text: str, school: School) -> str:
    """'football', 'other' or '' (the post doesn't say)."""
    if FOOTBALL.search(text) or any(h.lower() in school.football for h in re.findall(r"@(\w{1,15})", text)):
        return "football"
    return "other" if OTHER_SPORT.search(text) else ""


def sport_of(text: str, u: dict, school: School) -> str:
    """The sport of an offer or commitment: from the post, then the X bio, then the Hudl page."""
    said = post_sport(text, school)
    if said:
        return said
    bio = f'{u.get("name", "")} | {u.get("description", "")}'
    # "SS" alone doesn't count: it's a shortstop as often as a strong safety.
    if FOOTBALL.search(bio) or pos_groups(re.sub(r"\bSS\b", " ", bio)):
        return "football"
    if OTHER_SPORT.search(bio):
        return "other"
    r: dict = {"name": u.get("name", "")}
    Scan.set_hudl(r, profile_urls(u), own=True)
    return post_sport(hudl_text(r["hudl"]), school) if r.get("hudl") else ""


# An offer without the word: "Blessed to have the opportunity to play at @UMHB". Not a player
# looking back ("thankful for the opportunity to play here the past four years"), or a camp or visit.
CHANCE = re.compile(r"\bopportunity\b.{0,60}?\b(?:play|continue|compete|further)\b", re.I | re.S)
NOT_CHANCE = re.compile(r"\bhad the opportunity|\bpast\b|\blast\b|\byears? (?:at|here|with|of my)|\bseasons?\b|\bmy time\b|"
                        r"\benter(?:ed|ing)?\b|\bcamps?\b|\bvisit|\bopportunity to coach|\bgame ?day\b|\btonight\b|\bplayoffs?\b", re.I)


def chance(text: str, school: School) -> tuple[str, str] | None:
    """An offer from this school worded as an opportunity to play there, else None."""
    if CHANCE.search(text) and not NOT_CHANCE.search(text) and school.mentioned(text) \
            and re.search(r"\b(?:blessed|thankful|grateful|excited|honored)\b", text, re.I):
        return "offer", school.name
    return None


class Scan:
    def __init__(self, school: School, tess: str | None, skip_authors: set[str],
                 promoters: set[str] = frozenset()) -> None:
        self.promoters = promoters      # known aggregators: their posts are credited to the player named
        self.looked_up = 0
        self.s, self.tess, self.skip = school, tess, skip_authors
        self.recruits = load_json(RECRUITS, {}).setdefault(school.id, {})
        self.new: list[str] = []        # report lines
        self.ocr = 0

    def image_school(self, t: dict, media: dict, name: str) -> tuple[str, str]:
        """(school, image text) from a post's graphics; ('', '') without OCR."""
        if not self.tess:
            return "", ""
        photos = photos_of(t, media)
        if not photos:
            return "", ""
        self.ocr += len(photos)
        text = "\n".join(ocr_image(p, self.tess, lines=True) for p in photos)
        if self.s.alias_re.search(text):
            return self.s.name, text
        return school_in_image(text, [], name), text

    def record(self, u: dict) -> dict:
        key = u["username"].lower()
        r = self.recruits.setdefault(key, {"u": u["username"], "id": u.get("id", ""),
                                           "first_seen": today(), "offers": []})
        r["name"] = u.get("name", r.get("name", ""))
        r["bio"] = redact(u.get("description", r.get("bio", "")))[:300]
        r.update({k: v for k, v in bio_facts(r["bio"], r["name"]).items() if v})
        self.set_hudl(r, profile_urls(u), own=True)
        return r

    @staticmethod
    def set_hudl(r: dict, urls: list[str], own: bool) -> None:
        """Save the recruit's Hudl profile. A link in their X profile always counts; one in a post
        only if there's none yet and the Hudl page has their name (players share teammates' film)."""
        url = next((x for x in urls if is_hudl(x)), "")
        if not url or url == r.get("hudl_src") or (not own and r.get("hudl")):
            return
        final, title = url, ""
        if not own or not HUDL_ID.search(url):
            final, title = open_hudl(url)
        if not own:
            names = [w for w in re.findall(r"[a-z]+", r.get("name", "").lower()) if len(w) > 2]
            if not any(re.search(rf"\b{w}\b", title.lower()) for w in names):
                return
        m = HUDL_ID.search(final)
        if m:
            r["hudl"] = f"https://www.hudl.com/profile/{m.group(1)}"
        elif own and not r.get("hudl"):
            r["hudl"] = url  # didn't open just now; the link itself still works for a visitor
        else:
            return
        r["hudl_src"] = url

    def find_hudl(self, r: dict) -> int:
        """Look for a Hudl link in the recruit's own posts. Returns posts read."""
        r["hudl_checked"] = today()
        q, n = f'from:{r["u"]} url:"hudl.com" -is:retweet', 0
        try:
            rows = list(search(q, 10, {}, "all"))
        except SystemExit as e:
            print(f"  Hudl search failed for @{r['u']}: {str(e)[:120]}")
            return 0
        for t, u, _ in rows:
            n += 1
            self.set_hudl(r, profile_urls(u), own=True)
            self.set_hudl(r, post_urls(t), own=False)
        return n

    @staticmethod
    def add_offer(r: dict, school: str, t: dict, kind: str, src: str) -> bool:
        url = f'https://x.com/{r["u"]}/status/{t["id"]}'
        if any(o["url"] == url for o in r["offers"]):
            return False
        r["offers"].append({"school": school, "url": url, "date": t.get("created_at", "")[:10],
                            "type": kind, "from": src})
        return True

    def find_player(self, name: str, text: str) -> dict | None:
        """The tagged account belonging to the player a promoter's post names, from X profiles."""
        tags = [h for h in dict.fromkeys(x.lower() for x in re.findall(r"@(\w{1,15})", text))
                if h not in self.skip and h not in self.s.accounts() and h not in self.s.team_names
                and "coach" not in h][:10]
        if not tags:
            return None
        try:
            users = call_api("users/by", {"usernames": ",".join(tags), "user.fields": POST_PARAMS["user.fields"]}).get("data", [])
        except SystemExit as e:
            print(f"  profile lookup failed for {name}: {str(e)[:120]}")
            return None
        self.looked_up += len(users)
        words = [re.sub(r"[^a-z]", "", w) for w in name.lower().split()]
        for u in users:
            own = re.sub(r"[^a-z]", "", (u.get("name", "") + u["username"]).lower())
            if all(w in own for w in words) and not COACH_BIO.search(u.get("description", "")):
                return u
        return None

    def credit(self, t: dict, u: dict, text: str) -> None:
        """A promoter's post about a player's offer from this school: save the player, not the promoter."""
        # classify() expects a player's own wording; put news wording in the same form.
        plain = re.sub(r"\bcommits to\b", "committed to", text, flags=re.I)
        plain = re.sub(r"\b(?:receives|earns|earned|lands|landed|gets|got|picks up|picked up)\b(?=[^.!\n]{0,30}\boffer)",
                       "received", plain, flags=re.I)
        c, m = classify(plain), THIRD_PERSON.search(text)
        if not c or not m or not self.s.is_me(self.s.school_name(c[1])):
            return
        kind, name = c[0], m.group(1)
        url = f'https://x.com/{u["username"]}/status/{t["id"]}'
        date = t.get("created_at", "")[:10]
        what = "committed to" if kind == "commit" else f"{kind} from"
        via = f"via [@{u['username']}]({url})"
        player = self.find_player(name, text)
        if not player:
            print(f"  {name}: {what} {self.s.name} per @{u['username']}, but no matching account is tagged")
            self.new.append(f"- **{name}** {what} {self.s.name} · {via} (X account not found, so not on the page)")
            return
        known = player["username"].lower() in self.recruits
        sport = post_sport(text, self.s) if known else sport_of(text, player, self.s)
        if sport == "other" or (not known and not sport):
            print(f"  Skipped @{player['username']}: {sport or 'unclear'} sport")
            return
        r = self.record(player)
        info = {"url": url, "date": date, "type": kind, "text": redact(text)[:280], "via": u["username"]}
        news = not known
        if kind == "commit" and (r.get("commit") or {}).get("date", "") < date:
            news = news or not (r.get("commit") or {}).get("mine")
            r["commit"] = {"school": self.s.name, "url": url, "date": date, "mine": True}
        if not r.get("offer"):
            r["offer"] = info
            news = True
        if news:
            self.new.append(f"- **{r['name']}** ([@{r['u']}](https://x.com/{r['u']})) {what} {self.s.name} · {via}")

    def handle(self, t: dict, u: dict, media: dict, from_search: bool) -> None:
        """One offer/commitment post by its author (the recruit)."""
        if not u.get("username"):
            return
        author = u["username"].lower()
        text = text_of(t)
        if from_search and (author in self.promoters or (
                author not in self.skip and author not in self.recruits and author not in self.s.accounts()
                and about_someone_else(text, u.get("name", ""), u.get("description", "")))):
            self.credit(t, u, text)
            return
        if author in self.skip or author in self.s.accounts():
            return
        if author not in self.recruits and (NOT_SELF.search(text) or COACH_BIO.search(u.get("description", ""))
                                            or re.search(r"coach", author)
                                            or about_someone_else(text, u.get("name", ""), u.get("description", ""))):
            return  # a coach, parent, fan or promoter posting about someone else
        c = classify(text) or chance(text, self.s)
        if not c:
            return
        kind, school = c
        if not MENTION_AFTER.search(text) and (not school or school.startswith("@")):
            # No school right after "offer from", so any account found is just someone the post thanks.
            other = self.s.colleges.tagged(text)
            school = self.s.name if self.s.alias_re.search(text) or (not other and self.s.mentioned(text)) else other
        elif school.startswith("@") and not self.s.is_me(school) and self.s.school_name(school) == school \
                and (author in self.recruits or self.s.mentioned(text)):
            school = self.s.colleges.look_up(school[1:]) or school
        src = "post" if school and not school.startswith("@") else ("tag" if school else "")
        if not school or (school.startswith("@") and not self.s.is_me(school)
                          and self.s.school_name(school) == school):
            img, _ = self.image_school(t, media, u.get("name", ""))
            if img and self.s.readable(img):
                school, src = img, "image"
        school = self.s.school_name(school)
        mine = self.s.is_me(school) or (not school and from_search and self.s.mentioned(text))
        known = author in self.recruits
        if not mine and not known:
            return  # someone else's offer, from a player we don't follow
        if self.s.alias_re.fullmatch(u.get("name", "").strip()) or self.s.alias_re.fullmatch(author):
            return  # the university itself: "we're committed to helping students"
        if known:
            if post_sport(text, self.s) == "other":
                return  # a football recruit's baseball or track offer
        else:
            sport = sport_of(text, u, self.s)
            if sport != "football":
                print(f"  Skipped @{u['username']}: {sport or 'unclear'} sport")
                if not sport:
                    self.new.append(f"- {u.get('name')} ([@{u['username']}](https://x.com/{u['username']})) posted a "
                                    f"{self.s.name} {kind}, but the sport isn't clear, so it's not on the page · "
                                    f"[post](https://x.com/{u['username']}/status/{t['id']})")
                return
        r = self.record(u)
        if mine:
            school = self.s.name
        self.set_hudl(r, post_urls(t), own=False)
        url = f'https://x.com/{u["username"]}/status/{t["id"]}'
        date = t.get("created_at", "")[:10]
        if kind == "commit":
            if not r.get("commit") or r["commit"]["date"] <= date:
                fresh = r.get("commit", {}).get("url") != url
                r["commit"] = {"school": school or "see post", "url": url, "date": date, "mine": mine}
                if fresh and date >= (dt.date.today() - dt.timedelta(days=7)).isoformat():
                    where = f"**{self.s.name}**" if mine else (school or "see post")
                    self.new.append(f"- **{r['name']}** ([@{r['u']}](https://x.com/{r['u']})) committed to {where} · [post]({url})")
            if mine and not r.get("offer"):
                r["offer"] = {"url": url, "date": date, "type": "commit", "text": redact(text)[:280]}
            return
        if mine:
            # The recruit's own post replaces a commitment or a promoter's post.
            if not r.get("offer") or r["offer"].get("type") == "commit" or r["offer"].get("via"):
                r["offer"] = {"url": url, "date": date, "type": kind, "text": redact(text)[:280]}
                if not known:
                    self.new.append(f"- **{r['name']}** ([@{r['u']}](https://x.com/{r['u']})) "
                                    f"{'walk-on offer' if kind == 'walk-on offer' else 'offer'} from {self.s.name} · [post]({url})")
            return
        self.add_offer(r, school or "?", t, kind, src)

    def research(self, r: dict, budget: int) -> int:
        """A recruit's own offer and commitment posts: all of them the first time (about two years
        back), then only newer ones. Returns posts read."""
        q = f'from:{r["u"]} {TERMS} -is:retweet'
        params: dict = {}
        if r.get("last_id"):
            params["since_id"] = r["last_id"]
        else:
            start = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=365 * RESEARCH_YEARS)
            params["start_time"] = start.strftime("%Y-%m-%dT%H:%M:%SZ")
        n, top = 0, r.get("last_id", "")
        before = {o["school"].lower() for o in r["offers"]}
        try:
            rows = list(search(q, budget, params, "all"))
        except SystemExit as e:  # full archive unavailable on this plan: last 7 days only
            print(f"  archive search failed for @{r['u']} ({e}); using recent search")
            params.pop("start_time", None)
            rows = list(search(q, budget, params, "recent"))
        for t, u, media in rows:
            n += 1
            top = max(top, t["id"], key=lambda x: (len(x), x))
            if u.get("username", "").lower() == r["u"].lower():
                self.handle(t, u, media, from_search=False)
        r["last_id"] = top
        r["checked"] = today()
        r.setdefault("researched", today())
        fresh = sorted({o["school"] for o in r["offers"] if o["school"].lower() not in before and o["school"] != "?"})
        if fresh and r.get("researched") != today():
            self.new.append(f"- **{r['name']}** ([@{r['u']}](https://x.com/{r['u']})) new offers: {', '.join(fresh)}")
        return n


def find_school(r: dict) -> None:
    """Save r["hs"]. A school read from Hudl is kept; one from the bio is replaced once there's Hudl."""
    if (r.get("hs") or {}).get("from") == "hudl":
        return
    hs, src = (from_hudl(r["hudl"]) if r.get("hudl") else {}), "hudl"
    if not hs:
        hs, src = from_bio(r.get("bio", "")), "bio"
    if hs:
        cls = hs.pop("cls", "")
        if cls and not r.get("cls"):
            r["cls"] = cls
        if hs["name"].isupper() and len(hs["name"]) > 4:
            hs["name"] = hs["name"].title()  # "TAYLOR HS"
        r["hs"] = {**hs, "from": src}


def look_back(scan: Scan, back: dict, budget: int) -> tuple[int, int]:
    """Older offers, newest first, from now back to back["since"] on the full archive. Progress is
    kept in `back`, so a run that reaches the cap is continued by the next one. (posts read, failures)"""
    read = failed = 0
    for q in back["queries"]:
        if q in back["done"]:
            continue
        if read >= budget:
            break
        params = {"start_time": f"{back['since']}T00:00:00Z"}
        if back["until"].get(q):
            params["until_id"] = back["until"][q]
        n, room, oldest = 0, budget - read, ""
        try:
            for t, u, media in search(q, room, params, "all"):
                n += 1
                oldest = t.get("created_at", "")[:10]
                back["until"][q] = t["id"]
                back.setdefault("newest", {}).setdefault(q, t["id"])
                scan.handle(t, u, media, from_search=True)
        except SystemExit as e:
            print(f"Look back failed: {str(e)[:200]}")
            failed += 1
            read += n
            continue
        read += n
        if n < room:
            back["done"].append(q)
            print(f"Look back: {n} posts read; finished back to {back['since']}")
        else:
            print(f"Look back: {n} posts read, back to {oldest}; cap reached. "
                  f"Run again with the same date to continue.")
    if len(back["done"]) == len(back["queries"]) and not read and not failed:
        print(f"Look back to {back['since']} was already finished")
    return read, failed


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--school", default="umhb")
    ap.add_argument("--max-posts", type=int, default=100, help="daily search cap (posts)")
    ap.add_argument("--max-research", type=int, default=200, help="per-recruit lookups cap (posts)")
    ap.add_argument("--since", help="one-time look back for older offers, from this date (YYYY-MM-DD); "
                                    "run again with the same date to continue after the cap")
    ap.add_argument("--max-backfill", type=int, default=1000, help="look-back cap (posts)")
    ap.add_argument("--max-hudl", type=int, default=50, help="Hudl link lookups cap (posts)")
    ap.add_argument("--report", help="write new offers/commitments (markdown) here")
    ap.add_argument("--page-only", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    if a.since:
        try:
            if not dt.date(2006, 3, 21) <= dt.date.fromisoformat(a.since) < dt.date.today():
                raise ValueError
        except ValueError:
            ap.error("--since must be a past date like 2026-09-01")

    schools = json.loads((ROOT / "schools.json").read_text(encoding="utf-8"))["schools"]
    me = next(s for s in schools if s["id"] == a.school)
    school = School(me, schools, load_json(RECRUITS, {}).get(me["id"], {}))
    if a.dry_run:
        for q in school.queries():
            print(len(q), q)
        return 0
    if a.page_only:
        write_page(school)
        return 0

    # Not recruits: the school's own players, ASC team accounts and news aggregators.
    skip = {h.lower() for h in load_aggregators()} | set(school.team_names)
    skip |= {p["x_handle"].lower().lstrip("@") for p in load_watchlist() if p["school_id"] == school.id and p.get("x_handle")}
    tess = find_tesseract()
    if not tess:
        print("Tesseract not found; offer graphics won't be read.")
    scan = Scan(school, tess, skip, {h.lower() for h in load_aggregators()})
    for h in [h for h in scan.recruits if h in skip]:  # saved before it was listed as an aggregator
        print(f"Removing @{h}: not a recruit")
        del scan.recruits[h]
    all_data = load_json(RECRUITS, {})
    all_data[school.id] = scan.recruits
    state = load_json(STATE, {})
    st = state.setdefault(school.id, {})

    # 1. The daily search.
    read = failed = 0
    back = st.get("backfill", {})
    if a.since and back.get("since") != a.since:
        back = {"since": a.since, "queries": school.queries(), "until": {}, "done": []}
        st["backfill"] = back
    # A new look back starts from now, so it covers the daily search too.
    first_back = bool(a.since) and not back["until"] and not back["done"]
    for q in [] if first_back else school.queries():
        key = hashlib.md5(q.encode()).hexdigest()[:12]  # stable across runs
        newest = st.get(key, "")
        starts = [{"since_id": newest}, {}] if newest else [{}]
        for params in starts:
            try:
                for t, u, media in search(q, a.max_posts - read, params):
                    read += 1
                    newest = max(newest, t["id"], key=lambda x: (len(x), x))
                    scan.handle(t, u, media, from_search=True)
            except SystemExit as e:
                msg = str(e)
                if params and "since_id" in msg:  # last run was over 7 days ago: read all 7 days
                    print("Last search is too old to continue from; reading the last 7 days")
                    continue
                print(f"Search failed: {msg[:200]}")
                failed += 1
            else:
                if newest:
                    st[key] = newest
            break
    if a.since:
        n, bad = look_back(scan, back, a.max_backfill)
        read += n
        failed += bad
        if first_back:  # the daily search continues from here
            st.update({hashlib.md5(q.encode()).hexdigest()[:12]: top for q, top in back.pop("newest", {}).items()})
    print(f"Search: {read} posts read, {len(scan.recruits)} recruits saved")
    save_json(RECRUITS, all_data)  # keep what's been paid for if a later step fails
    save_json(STATE, state)

    # 2. Research new recruits, then recheck uncommitted ones weekly.
    used = 0
    week_ago = (dt.date.today() - dt.timedelta(days=RECHECK_DAYS)).isoformat()
    todo = [r for r in scan.recruits.values() if not r.get("researched")]
    todo += [r for r in scan.recruits.values() if r.get("researched") and not r.get("commit")
             and r.get("checked", "") <= week_ago]
    for r in todo:
        if used >= a.max_research:
            print(f"Research cap reached; {len(todo)} recruits waiting for the next run")
            break
        used += scan.research(r, min(40, a.max_research - used))
    print(f"Research: {used} posts read; {scan.ocr} images read; {scan.looked_up} profiles looked up")

    # 3. Hudl links for recruits whose X profile has none, at most once a month each.
    month_ago = (dt.date.today() - dt.timedelta(days=30)).isoformat()
    hudl = 0
    for r in scan.recruits.values():
        if not r.get("hudl") and r.get("hudl_checked", "") <= month_ago and hudl < a.max_hudl:
            hudl += scan.find_hudl(r)
    used += hudl
    print(f"Hudl: {sum(1 for r in scan.recruits.values() if r.get('hudl'))} of {len(scan.recruits)} recruits; {hudl} posts read")

    # 4. High schools, from each recruit's Hudl page or X bio. Free: no X calls.
    for r in scan.recruits.values():
        find_school(r)
    print(f"High schools: {sum(1 for r in scan.recruits.values() if r.get('hs'))} of {len(scan.recruits)} recruits")

    save_json(RECRUITS, all_data)
    save_json(STATE, state)
    write_page(school)
    if a.report and scan.new:
        from pathlib import Path
        lines = scan.new[:100]
        if len(scan.new) > 100:  # a look back can find more than a GitHub issue can hold
            lines.append(f"- …and {len(scan.new) - 100} more on the recruiting page")
        Path(a.report).write_text(f"### {school.name} recruiting ({len(scan.new)})\n" + "\n".join(lines) + "\n", encoding="utf-8")
    est = (read + used) * 0.005
    print(f"Estimated X cost this run: ${est:.2f}")
    return 1 if failed else 0  # results are saved either way; the Action shows the failure


def write_page(school: School) -> None:
    """docs/recruits.html from recruits_template.html with the recruits embedded."""
    recs = load_json(RECRUITS, {}).get(school.id, {})
    portal = {}
    tracker = DATA / "tracker.csv"
    if tracker.exists():
        import csv
        with tracker.open(encoding="utf-8") as f:
            for row in csv.DictReader(f):
                for h in row["x_handle"].split(","):
                    if h.strip():
                        portal[h.strip().lower()] = row["school"]
    out = []
    for r in recs.values():
        if not r.get("offer") and not (r.get("commit") or {}).get("mine"):
            continue
        offers = sorted(r.get("offers", []), key=lambda o: o["date"])
        seen, uniq = set(), []
        for o in offers:  # one entry per school, earliest post
            k = school.school_name(o["school"]).lower()
            if k in seen or school.is_me(o["school"]):
                continue
            seen.add(k)
            uniq.append({"s": school.school_name(o["school"]), "u": o["url"], "d": o["date"],
                         "w": o["type"] == "walk-on offer"})
        hs = r.get("hs") or {}
        uil = classify_school(hs)
        # Show the city when the name alone is unclear: "United (Beaumont)".
        city = hs.get("city", "") if hs.get("city", "").lower() not in hs.get("name", "").lower() else ""
        if hs.get("state") not in ("TX", "", None):
            city = ", ".join(x for x in (hs.get("city"), hs["state"]) if x)
        c = r.get("commit") or {}
        status = "Committed" if c.get("mine") else ("Elsewhere" if c else "Offered")
        out.append({
            "u": r["u"], "n": r.get("name") or r["u"], "bio": r.get("bio", ""),
            "pos": r.get("pos", ""), "cls": r.get("cls", ""), "st": status,
            "od": (r.get("offer") or {}).get("date", ""), "ou": (r.get("offer") or {}).get("url", ""),
            "ow": (r.get("offer") or {}).get("type") == "walk-on offer",
            "oq": (r.get("offer") or {}).get("text", ""),
            "cs": school.school_name(c.get("school", "")), "cu": c.get("url", ""), "cd": c.get("date", ""),
            "off": uniq, "portal": portal.get(r["u"].lower(), ""),
            "xf": bool(TRANSFER.search(r.get("bio", ""))),
            "seen": r.get("first_seen", ""), "chk": r.get("checked", ""),
            "hudl": r.get("hudl", ""),
            "hs": hs.get("name", ""), "hc": city, "uc": uil.get("class", ""), "ud": uil.get("division", ""),
        })
    data = {"updated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            "school": school.name, "recruits": out}
    blob = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    page = (ROOT / "recruits_template.html").read_text(encoding="utf-8").replace("/*DATA*/", blob)
    DOCS.mkdir(exist_ok=True)
    (DOCS / "recruits.html").write_text(page, encoding="utf-8")
    print(f"Wrote docs/recruits.html ({len(out)} recruits)")


if __name__ == "__main__":
    sys.exit(main())
