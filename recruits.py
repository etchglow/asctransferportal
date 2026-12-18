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
the team in offer posts are learned (data/recruit_coaches.json) and searched once seen 3 times.
"""
from __future__ import annotations

import argparse
import hashlib
import datetime as dt
import json
import re
import sys
import time

from player_updates import classify, school_in_image
from teammate_scan import find_tesseract, ocr_image, pos_groups
from x_search import DATA, ROOT, call_api, load_aggregators, load_watchlist, redact

RECRUITS = DATA / "recruits.json"
STATE = DATA / "recruit_state.json"
COACHES = DATA / "recruit_coaches.json"
DOCS = ROOT / "docs"
MAX_QUERY = 512
COACH_MIN = 3          # times an account must be tagged with the team before it's searched
RECHECK_DAYS = 7
RESEARCH_YEARS = 2
TERMS = "(offer OR offered OR committed OR commit OR commitment OR PWO)"

POST_PARAMS = {
    "tweet.fields": "created_at,author_id,attachments,note_tweet",
    "expansions": "author_id,attachments.media_keys",
    "user.fields": "username,name,description",
    "media.fields": "type,url",
}


def today() -> str:
    return dt.date.today().isoformat()


def load_json(path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def save_json(path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


class School:
    """One recruiting school: its names, team accounts and coach accounts."""

    def __init__(self, s: dict, all_schools: list[dict], coaches: dict) -> None:
        self.id, self.name = s["id"], s["name"]
        self.aliases = list(dict.fromkeys(a for a in s["aliases"] + [s["name"]] if len(a) > 2))
        self.team = [h.lower() for h in s.get("team_x", [])]
        learned = [h for h, n in coaches.get(self.id, {}).items() if n >= COACH_MIN]
        self.coaches = sorted({h.lower() for h in s.get("coach_x", []) + learned})
        self.alias_re = re.compile(r"(?<![A-Za-z])(?:" + "|".join(
            re.escape(a) for a in sorted(self.aliases, key=len, reverse=True)) + r")(?![A-Za-z])", re.I)
        # Any ASC team account -> school name, for offers that only tag the team.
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

    def school_name(self, school: str) -> str:
        """'@CruFootball' -> 'Mary Hardin-Baylor'; other names unchanged."""
        if school.startswith("@"):
            h = school[1:].lower()
            if h in self.team_names:
                return self.team_names[h]
            if h in self.coaches:
                return self.name
        return school


def text_of(t: dict) -> str:
    return (t.get("note_tweet") or {}).get("text") or t.get("text", "")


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

BIO_CLASS = re.compile(r"(?:class of|c/o|co)\s*'?\s*(?:20)?(2\d)\b|(?<!\d)'(2\d)\b|\b(20[23]\d)\b(?!\s*-)", re.I)


def bio_facts(bio: str) -> dict:
    """Position group(s) and recruiting class from an X bio ('6'2 WR/DB | Class of 2027')."""
    m = BIO_CLASS.search(bio or "")
    cls = ""
    if m:
        y = next(g for g in m.groups() if g)
        cls = y if len(y) == 4 else "20" + y
    groups = sorted(pos_groups(bio or ""))
    return {"cls": cls, "pos": "/".join(groups)}


class Scan:
    def __init__(self, school: School, tess: str | None, skip_authors: set[str], coaches: dict) -> None:
        self.s, self.tess, self.skip, self.coaches = school, tess, skip_authors, coaches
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

    def learn_coaches(self, text: str) -> None:
        """Accounts tagged alongside the team in an offer for this school, that look like coaches."""
        for h in re.findall(r"@(\w{1,15})", text):
            h = h.lower()
            if h not in self.s.team and re.search(r"coach|^c_|^cb_|^dc_|^oc_", h):
                d = self.coaches.setdefault(self.s.id, {})
                d[h] = d.get(h, 0) + 1

    def record(self, u: dict) -> dict:
        key = u["username"].lower()
        r = self.recruits.setdefault(key, {"u": u["username"], "id": u.get("id", ""),
                                           "first_seen": today(), "offers": []})
        r["name"] = u.get("name", r.get("name", ""))
        r["bio"] = redact(u.get("description", r.get("bio", "")))[:300]
        r.update({k: v for k, v in bio_facts(r["bio"]).items() if v})
        return r

    @staticmethod
    def add_offer(r: dict, school: str, t: dict, kind: str, src: str) -> bool:
        url = f'https://x.com/{r["u"]}/status/{t["id"]}'
        if any(o["url"] == url for o in r["offers"]):
            return False
        r["offers"].append({"school": school, "url": url, "date": t.get("created_at", "")[:10],
                            "type": kind, "from": src})
        return True

    def handle(self, t: dict, u: dict, media: dict, from_search: bool) -> None:
        """One offer/commitment post by its author (the recruit)."""
        if not u.get("username"):
            return
        author = u["username"].lower()
        if author in self.skip or author in self.s.accounts():
            return
        text = text_of(t)
        if author not in self.recruits and (NOT_SELF.search(text) or COACH_BIO.search(u.get("description", ""))
                                            or re.search(r"coach", author)):
            return  # a coach, parent or fan congratulating someone, not the recruit's own post
        c = classify(text)
        if not c:
            return
        kind, school = c
        src = "post" if school and not school.startswith("@") else ("tag" if school else "")
        if not school or (school.startswith("@") and not self.s.is_me(school)
                          and school[1:].lower() not in self.s.team_names):
            img, _ = self.image_school(t, media, u.get("name", ""))
            if img:
                school, src = img, "image"
        school = self.s.school_name(school)
        mine = self.s.is_me(school) or (not school and from_search and self.s.mentioned(text))
        known = author in self.recruits
        if not mine and not known:
            return  # someone else's offer, from a player we don't follow
        r = self.record(u)
        if mine:
            school = self.s.name
            self.learn_coaches(text)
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
            if not r.get("offer") or r["offer"].get("type") == "commit":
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


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--school", default="umhb")
    ap.add_argument("--max-posts", type=int, default=100, help="daily search cap (posts)")
    ap.add_argument("--max-research", type=int, default=200, help="per-recruit lookups cap (posts)")
    ap.add_argument("--report", help="write new offers/commitments (markdown) here")
    ap.add_argument("--page-only", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    schools = json.loads((ROOT / "schools.json").read_text(encoding="utf-8"))["schools"]
    me = next(s for s in schools if s["id"] == a.school)
    coaches = load_json(COACHES, {})
    school = School(me, schools, coaches)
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
    scan = Scan(school, tess, skip, coaches)
    all_data = load_json(RECRUITS, {})
    all_data[school.id] = scan.recruits
    state = load_json(STATE, {})
    st = state.setdefault(school.id, {})

    # 1. The daily search.
    read = 0
    for q in school.queries():
        key = hashlib.md5(q.encode()).hexdigest()[:12]  # stable across runs
        params = {"since_id": st[key]} if st.get(key) else {}
        newest = st.get(key, "")
        try:
            for t, u, media in search(q, a.max_posts - read, params):
                read += 1
                newest = max(newest, t["id"], key=lambda x: (len(x), x))
                scan.handle(t, u, media, from_search=True)
        except SystemExit as e:
            msg = str(e)
            if "since_id" in msg:  # older than 7 days: start fresh
                st.pop(key, None)
            print(f"Search failed: {msg[:200]}")
            continue
        if newest:
            st[key] = newest
    print(f"Search: {read} posts read, {len(scan.recruits)} recruits saved")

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
    print(f"Research: {used} posts read; {scan.ocr} images read")

    save_json(RECRUITS, all_data)
    save_json(STATE, state)
    save_json(COACHES, coaches)
    write_page(school)
    if a.report and scan.new:
        from pathlib import Path
        Path(a.report).write_text(f"### {school.name} recruiting ({len(scan.new)})\n" + "\n".join(scan.new) + "\n", encoding="utf-8")
    est = (read + used) * 0.005
    print(f"Estimated X cost this run: ${est:.2f}")
    return 0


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
            "seen": r.get("first_seen", ""), "chk": r.get("checked", ""),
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
