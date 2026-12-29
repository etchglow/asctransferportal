"""Find portal announcements through teammates' reposts.

Reads recent posts from every known player account at a school: their own posts plus
what they reposted or quoted. A post counts when it looks like a portal announcement
and its author is on an ASC roster. This catches posts text search misses: no school
name, or only an image with "Recruitment 110% open".

  py teammate_scan.py                         # all schools; each account since its last scan
  py teammate_scan.py --school hsu --since 2026-11-01 --max-per-user 30
  py teammate_scan.py --dry-run               # list the accounts it would read
  py teammate_scan.py --catch-up 2026-11-01   # also search portal players' older posts for
                                              # commitments and offers, once

Signal strength:
  strong  - portal wording ("transfer portal", "entering the portal")
  weak    - recruiting wording ("recruitment open", "years of eligibility", "NCAA ID",
            "DMs open"). Counted only when the author is on a roster, since high-school
            recruits post the same phrases.
New hits go to data/x_posts.jsonl. Handles of roster-matched authors go to handles_manual.csv.

Image OCR: many announcements are a graphic with no wording in the post itself. When
Tesseract is installed (the GitHub Action installs it), photos are read with OCR for
posts with no portal wording whose author is a rostered player or names the school in
their bio. Without Tesseract this step is skipped.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

from player_updates import classify, read_updates, rewrite as rewrite_updates, save as save_updates, school_in_image, school_named
from x_search import DATA, MAX_QUERY_LEN, POSTS, call_api, first_last_in, load_aggregators, load_watchlist, post_line, read_posts, redact

STATE = DATA / "teammate_state.json"
STRONG = re.compile(
    r"transfer portal|#transferportal|\b(enter(ed|ing)?|in|into) (my name )?(in(to)? )?the portal\b", re.I)
WEAK = re.compile(
    r"recruitment\s+(is\s+)?(\d+\s*%\s*)?(officially\s+)?open|recruiting\s+is\s+open"
    r"|\d\s*(\+\s*)?(yrs?|years?)\s+(of\s+)?eligibility|eligibility\s+(remaining|left)"
    r"|ncaa\s*(id|#)|dms?\s+(are\s+)?open|uncommitted|continue (my|playing).{0,40}(career|next level)",
    re.I)


def find_tesseract() -> str | None:
    return shutil.which("tesseract") or next(
        (p for p in (r"C:\Program Files\Tesseract-OCR\tesseract.exe",) if os.path.exists(p)), None)


def ocr_image(url: str, exe: str, lines: bool = False) -> str:
    """Download an X photo and return its text (one line per text line with lines=True).
    Only pbs.twimg.com images are fetched."""
    u = urllib.parse.urlparse(url)
    if u.scheme != "https" or u.hostname != "pbs.twimg.com":
        return ""
    fd, path = tempfile.mkstemp(suffix=os.path.splitext(u.path)[1] or ".jpg")
    os.close(fd)
    try:
        req = urllib.request.Request(f"{url}?name=large", headers={"User-Agent": "asc-portal-monitor/0.1"})
        with urllib.request.urlopen(req, timeout=30) as r, open(path, "wb") as f:
            f.write(r.read(10_000_000))
        out = subprocess.run([exe, path, "stdout"], capture_output=True, text=True, timeout=60)
        if lines:
            return "\n".join(" ".join(l.split()) for l in out.stdout.splitlines() if l.strip())
        return " ".join(out.stdout.split())
    except Exception as e:  # a failed image shouldn't stop the scan
        print(f"  OCR failed for {url}: {e}")
        return ""
    finally:
        os.remove(path)


POSITIONS = {
    "QB": r"qb|quarterback",
    "RB": r"rb|hb|fb|running ?back|halfback|fullback",
    "WR": r"wr|wide ?receiver|receiver|slot",
    "TE": r"te|tight ?end",
    "OL": r"i?ol|ot|og|offensive ?line(?:man)?|guard|center",
    "DL": r"dl|dt|de|nt|edge|defensive ?(?:line(?:man)?|tackle|end)|nose ?tackle",
    "LB": r"lb|olb|ilb|mlb|linebacker",
    "DB": r"db|cb|fs|ss|safety|corner(?:back)?|nickel|defensive ?back",
    "ST": r"ls|kicker|punter|long ?snapper",
}
_POS_RE = {g: re.compile(rf"(?<![a-z])(?:{p})(?![a-z])", re.I) for g, p in POSITIONS.items()}


_WEIGHT = re.compile(r"(?<!\d)[1-9]\d\d[\s-]*lbs?(?![a-z])", re.I)  # "280lb" isn't a linebacker


def pos_groups(text: str) -> set[str]:
    """Position groups named in text: 'DT/NT/DE' -> {'DL'}; 'Defensive Back' -> {'DB'}."""
    text = _WEIGHT.sub(" ", text or "")
    return {g for g, r in _POS_RE.items() if r.search(text)}


# A screenshot of the player's NCAA Transfer Portal record: "Transfer Portal" plus the
# record's field labels. OCR often mangles a few letters, so any two labels will do.
SCREENSHOT_FIELDS = re.compile(
    r"date entered|entered on|portal entry|status|active|institution|ncaa id|sport|"
    r"division|eligibility|withdrawn|notification of transfer|student[- ]athlete", re.I)


def is_portal_screenshot(img_text: str) -> bool:
    return bool(re.search(r"p[o0]rta[l1i|]", img_text, re.I)) and len(
        {m.group(0).lower() for m in SCREENSHOT_FIELDS.finditer(img_text)}) >= 2


def tracker_rows() -> list[dict]:
    """The tracker as last built: one row per portal player."""
    path = DATA / "tracker.csv"
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def save_handles(rows: list[list[str]]) -> None:
    if rows:
        with (DATA / "handles_manual.csv").open("a", newline="", encoding="utf-8") as f:
            csv.writer(f, lineterminator="\n").writerows(rows)


def save_portal_accounts(known: set[str]) -> int:
    """Players the X search found by their own portal post: save their accounts, so their later
    posts (offers, commitments) are read too. The account's name must be the player's."""
    aggs = {a.lower() for a in load_aggregators()}
    today = dt.date.today()
    season = f"{today.year if today.month >= 8 else today.year - 1}-08-01"
    rows = []
    for p in read_posts():
        h, who = (p.get("username") or ""), p.get("players") or []
        if (p.get("created_at") or "") < season or not h or h.lower() in known | aggs or p.get("tagged") or len(who) != 1:
            continue
        m = re.match(r"(.+?) \((\w+),", who[0])
        if m and first_last_in(m.group(1), norm_words(p.get("author_name") or "")):
            rows.append([m.group(2), m.group(1), h, "", f"auto: own portal post, {today}"])
            known.add(h.lower())
            print(f"  Now reading @{h} ({m.group(1)})")
    save_handles(rows)
    return len(rows)


def norm_words(s: str) -> set[str]:
    return set(re.findall(r"[a-z]+", re.sub(r"['’`]", "", s.lower())))


class Rosters:
    """Matches an X account to an ASC player: by known handle first, then by name."""

    def __init__(self) -> None:
        self.players = load_watchlist()
        schools = json.loads((DATA.parent / "schools.json").read_text(encoding="utf-8"))["schools"]
        self.aliases = {s["id"]: s["aliases"] + [s["name"]] + s.get("team_x", []) for s in schools}
        self.by_handle: dict[str, dict] = {}
        for p in self.players:
            if p["x_handle"]:
                self.by_handle[p["x_handle"].lower()] = p
        manual = DATA / "handles_manual.csv"
        if manual.exists():
            with manual.open(newline="", encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    if not r.get("x_handle"):
                        continue
                    hit = next((p for p in self.players if p["school_id"] == r["school_id"]
                                and p["name"].lower() == r["name"].lower()), None)
                    # Players you added who aren't on a roster (e.g. Davian Arthur) still count.
                    self.by_handle[r["x_handle"].lower().lstrip("@")] = hit or {
                        "school_id": r["school_id"], "name": r["name"], "position": "?", "x_handle": r["x_handle"]}

        # A portal player only known by the handle a news account tagged ("@name" on the tracker).
        for r in tracker_rows():
            if r["name"].startswith("@") and r["name"][1:].lower() not in self.by_handle:
                sid = next((s["id"] for s in schools if s["name"] == r["school"]), "")
                self.by_handle[r["name"][1:].lower()] = {"school_id": sid, "name": r["name"], "position": "?",
                                                         "x_handle": r["name"][1:]}

    def name_candidates(self, user: dict) -> list[dict]:
        """Roster players whose first and last names appear in the account's display name."""
        words = norm_words(user.get("name", ""))
        return [p for p in self.players if first_last_in(p["name"], words)]

    def match(self, user: dict, text: str = "") -> list[dict]:
        p = self.by_handle.get(user.get("username", "").lower())
        if p:
            return [p]
        words = norm_words(user.get("name", ""))
        # A name alone isn't enough: common names collide across schools (ETBU WR Jordan Jones
        # vs. a Campbell DT named Jordan Jones). The player's school must appear in the
        # author's bio or the post.
        # author's bio or the post, or the position in the post/bio must match the roster's.
        where = f'{user.get("description", "")} {text}'.lower()
        said = pos_groups(f'{user.get("description", "")} {user.get("name", "")} {text}')
        hits = []
        for p in self.players:
            if first_last_in(p["name"], words):
                school = any(a.lower() in where for a in self.aliases.get(p["school_id"], []))
                position = bool(said & pos_groups(p.get("position", "")))
                if school or position:
                    hits.append(p)
                else:
                    print(f'  name-only match ignored: @{user.get("username")} "{user.get("name")}" '
                          f'({"/".join(sorted(said)) or "no position"}) vs {p["name"]}, '
                          f'{p["school_id"]} {p.get("position", "")}')
        return hits

    def handles_for(self, school_id: str) -> list[str]:
        return sorted({h for h, p in self.by_handle.items() if p["school_id"] == school_id})


def lookup_ids(handles: list[str], cache: dict) -> dict[str, str]:
    missing = [h for h in handles if h not in cache]
    for i in range(0, len(missing), 100):
        res = call_api("users/by", {"usernames": ",".join(missing[i:i + 100])})
        for u in res.get("data", []):
            cache[u["username"].lower()] = u["id"]
    return {h: cache[h] for h in handles if h in cache}


TIMELINE_PARAMS = {
    "expansions": "author_id,referenced_tweets.id.author_id,attachments.media_keys,"
                  "referenced_tweets.id.attachments.media_keys",
    "tweet.fields": "created_at,referenced_tweets,note_tweet,author_id,attachments",
    "user.fields": "name,username,description",
    "media.fields": "type,url",
}


def fetch_timeline(uid: str, window: dict, n: int) -> dict:
    """One page (n posts at most, newest first) of an account's posts within window
    (since_id / start_time, optionally until_id)."""
    return call_api(f"users/{uid}/tweets", {**TIMELINE_PARAMS, **window, "max_results": n})


CATCH_UP_TERMS = ('(commit OR committed OR committing OR commitment OR signed OR transferring OR offer OR offered '
                  'OR "new home" OR "continuing my")')


def catch_up(handles: list[str], since: str, budget: int):
    """Older posts by these accounts that may announce an offer or commitment, from the full
    archive. Only matching posts are returned, so only those cost. Yields (post, author, media)."""
    batches: list[list[str]] = [[]]
    for h in handles:
        if len(f'({" OR ".join(batches[-1] + [f"from:{h}"])}) {CATCH_UP_TERMS} -is:retweet') > MAX_QUERY_LEN:
            batches.append([])
        batches[-1].append(f"from:{h}")
    n = 0
    for b in filter(None, batches):
        params = {**TIMELINE_PARAMS, "query": f'({" OR ".join(b)}) {CATCH_UP_TERMS} -is:retweet',
                  "start_time": f"{since}T00:00:00Z"}
        while True:
            if n >= budget:
                print(f"Catch-up stopped at its cap of {budget} posts; some accounts weren't checked")
                return
            res = call_api("tweets/search/all", {**params, "max_results": max(10, min(100, budget - n))})
            inc = res.get("includes", {})
            users = {u["id"]: u for u in inc.get("users", [])}
            media = {m["media_key"]: m for m in inc.get("media", [])}
            for t in res.get("data", []):
                n += 1
                yield t, users.get(t.get("author_id"), {}), media
            time.sleep(1.1)  # the archive allows about one request per second
            params["next_token"] = res.get("meta", {}).get("next_token")
            if not params["next_token"] or not res.get("data"):
                break
    print(f"Catch-up: {n} posts read from {len(handles)} accounts since {since} (~${n * 0.005:.2f})")


def backfill_schools(tess: str, rosters: "Rosters") -> int:
    """Saved offers/commitments whose post names no school (blank or only a tagged @account),
    and whose images were never read: fetch those posts once (about $0.005 each) and look for
    the school in their graphics. Each is marked image_checked so it's tried only once.
    Returns the number of images read."""
    saved = read_updates()
    todo = [u for u in saved if (not u.get("school") or u["school"].startswith("@"))
            and u.get("school_from") != "image" and not u.get("image_checked")]
    todo = [u for u in todo if not school_named_text(u)]  # the post itself names it after all
    if not todo:
        return 0
    n = 0
    for i in range(0, len(todo), 100):
        batch = todo[i:i + 100]
        try:
            res = call_api("tweets", {"ids": ",".join(u["id"] for u in batch),
                                      "expansions": "attachments.media_keys", "media.fields": "type,url"})
        except Exception as e:  # a failed lookup shouldn't stop the scan; try again next run
            print(f"Offer image backfill failed: {e}")
            return n
        media = {m["media_key"]: m for m in res.get("includes", {}).get("media", [])}
        posts = {t["id"]: t for t in res.get("data", [])}
        for u in batch:
            t = posts.get(u["id"], {})
            photos = [media[k]["url"] for k in t.get("attachments", {}).get("media_keys", [])
                      if k in media and media[k].get("type") == "photo" and media[k].get("url")][:4]
            n += len(photos)
            img_text = "\n".join(ocr_image(p, tess, lines=True) for p in photos)
            school = school_in_image(img_text, rosters.aliases.get(u["school_id"], []), u.get("name", ""))
            u["image_checked"] = True
            if img_text.strip():
                # Kept (phones/emails removed) so build_tracker can re-read it when the rules improve.
                u["image_text"] = redact(img_text)[:600]
            else:
                print(f"  No text read from the images of {u['url']}")
            if school:
                u["school"], u["school_from"] = school, "image"
                print(f"Offer school read from image: {u['name']} -> {school}  {u['url']}")
    rewrite_updates(saved)
    return n


def school_named_text(u: dict) -> str:
    s = school_named(u.get("text", ""))
    return s if s and not s.startswith("@") else ""


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--school", help="school id; default all schools")
    ap.add_argument("--since", help="YYYY-MM-DD for accounts never scanned (default: 14 days ago)")
    ap.add_argument("--max-per-user", type=int, default=30, help="posts per account per run (cost cap)")
    ap.add_argument("--rescan", action="store_true", help="read every account from --since again, ignoring where the last scan stopped")
    ap.add_argument("--catch-up", metavar="YYYY-MM-DD", help="also search portal players' posts since this date for commitments and offers")
    ap.add_argument("--max-catch-up", type=int, default=400, help="posts read by --catch-up (cost cap)")
    ap.add_argument("--no-ocr", action="store_true", help="skip reading text from images")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    tess = None if a.no_ocr else find_tesseract()
    print(f"Image OCR: {'on' if tess else 'off (Tesseract not installed)' if not a.no_ocr else 'off'}")

    schools = json.loads((DATA.parent / "schools.json").read_text(encoding="utf-8"))["schools"]
    if a.school:
        schools = [s for s in schools if s["id"] == a.school]
    since = a.since or (dt.date.today() - dt.timedelta(days=14)).isoformat()
    rosters = Rosters()
    if not a.dry_run and save_portal_accounts(set(rosters.by_handle)):
        rosters = Rosters()
    state = json.loads(STATE.read_text()) if STATE.exists() else {"ids": {}, "since_id": {}}
    # Accounts with more new posts than --max-per-user: handle -> {"after": the window that
    # was read, "until": oldest post read}. Later runs read the rest before newer posts.
    backlog: dict[str, dict] = state.setdefault("backlog", {})
    seen = set()
    if POSTS.exists():
        seen = {r["id"] for r in read_posts()}

    plan = {s["id"]: rosters.handles_for(s["id"]) for s in schools}
    for sid, hs in plan.items():
        print(f"[{sid}] {len(hs)} known player accounts")
    if a.dry_run:
        return 0

    found: dict[str, dict] = {}
    read = ocr_count = 0
    updates: list[dict] = []  # offers and commitments
    update_ids = {u["id"] for u in read_updates()}
    if tess:
        ocr_count += backfill_schools(tess, rosters)

    def check_update(t: dict, handle: str, media: dict) -> None:
        """Save an offer or commitment the player announces in his own post (or quote post)."""
        nonlocal ocr_count
        me = rosters.by_handle.get(handle.lower(), {})
        if t["id"] in update_ids or any(r.get("type") == "retweeted" for r in t.get("referenced_tweets", [])):
            return
        text = t.get("note_tweet", {}).get("text") or t.get("text", "")
        hit = classify(text)
        if not hit or not me:
            return
        kind, school = hit
        school_from = "post" if school and not school.startswith("@") else ""
        img_text = ""
        if not school_from and tess:
            # No school written in the post (or only a tagged account): read the graphic.
            photos = [media[k]["url"] for k in t.get("attachments", {}).get("media_keys", [])
                      if k in media and media[k].get("type") == "photo" and media[k].get("url")]
            img_text = "\n".join(ocr_image(u, tess, lines=True) for u in photos[:4])
            found_school = school_in_image(img_text, rosters.aliases.get(me["school_id"], []), me["name"])
            ocr_count += len(photos[:4])
            if found_school:
                school, school_from = found_school, "image"
        if school.startswith("@"):
            school_from = "tag"
        update_ids.add(t["id"])
        updates.append({
            "id": t["id"], "school_id": me["school_id"], "name": me["name"], "username": handle,
            "created_at": t.get("created_at", ""), "type": kind, "school": school, "school_from": school_from, "image_checked": bool(tess),
            "text": redact(text)[:500], "url": f"https://x.com/{handle}/status/{t['id']}",
        })
        if img_text.strip():
            updates[-1]["image_text"] = redact(img_text)[:600]

    if a.catch_up:
        on_tracker = {(r["school"], r["name"].lower()) for r in tracker_rows()}
        names = {s["id"]: s["name"] for s in schools}
        accounts = sorted(h for h, p in rosters.by_handle.items()
                          if (names.get(p["school_id"]), p["name"].lower()) in on_tracker)
        try:
            for t, u, media in catch_up(accounts, a.catch_up, a.max_catch_up):
                check_update(t, u.get("username", "").lower(), media)
        except SystemExit as e:  # the daily scan below still runs
            print(f"Catch-up failed: {str(e)[:200]}")
    for s in schools:
        ids = lookup_ids(plan[s["id"]], state["ids"])
        for handle, uid in ids.items():
            limit = max(5, min(100, a.max_per_user))
            pages = []
            gap = None if a.rescan else backlog.get(handle)
            if gap:
                # Older posts an earlier run had no room for: read those first.
                res = fetch_timeline(uid, {**gap["after"], "until_id": gap["until"]}, limit)
                pages.append(res)
                got = res.get("data", [])
                if got and res.get("meta", {}).get("next_token"):
                    gap["until"] = min((t["id"] for t in got), key=int)
                else:
                    del backlog[handle]
                    gap = None
            left = limit - sum(len(p.get("data", [])) for p in pages)
            if not gap and left >= 5:  # the API's smallest page is 5
                last = state["since_id"].get(handle)
                window = {"since_id": last} if last and not a.rescan else {"start_time": f"{since}T00:00:00Z"}
                res = fetch_timeline(uid, window, left)
                pages.append(res)
                got = res.get("data", [])
                if got:
                    newest = max((t["id"] for t in got), key=int)
                    if int(newest) > int(last or 0):
                        state["since_id"][handle] = newest
                    if res.get("meta", {}).get("next_token") and not a.rescan:
                        # More posts than the per-account cap: remember the gap below the
                        # oldest one read. (A rescan stays a one-off, so it leaves no gap.)
                        backlog[handle] = {"after": window, "until": min((t["id"] for t in got), key=int)}
            own = [t for p in pages for t in p.get("data", [])]
            read += len(own)
            inc = [p.get("includes", {}) for p in pages]
            users = {u["id"]: u for i in inc for u in i.get("users", [])}
            media = {m["media_key"]: m for i in inc for m in i.get("media", [])}
            for t in own:
                check_update(t, handle, media)
            # Candidates: the player's own original posts, plus every post they reposted or quoted.
            cands = [t for t in own if not t.get("referenced_tweets")] + [t for i in inc for t in i.get("tweets", [])]
            for t in cands:
                if t["id"] in seen or t["id"] in found:
                    continue
                text = t.get("note_tweet", {}).get("text") or t.get("text", "")
                author = users.get(t.get("author_id"), {})
                players = rosters.match(author, text)
                tagged = False
                if not players:  # a news/edits account: credit the known players it @-mentions
                    players = [rosters.by_handle[h.lower()] for h in dict.fromkeys(re.findall(r"@(\w{1,15})", text))
                               if h.lower() in rosters.by_handle]
                    tagged = bool(players)
                if len(players) > 1 and not tagged:  # same name at two schools: prefer this school
                    players = [p for p in players if p["school_id"] == s["id"]] or players
                bio = (author.get("description", "") + " " + text).lower()
                tied = bool(players) or any(x.lower() in bio for x in s["aliases"])
                strong, weak = bool(STRONG.search(text)), bool(WEAK.search(text))
                via_ocr = screenshot = False
                # Read the post's photos when (a) the post has no wording but its author is tied to
                # the school (the graphic may say "portal"), or (b) the author shares a roster
                # player's name but nothing confirmed it: a portal-entry screenshot or graphic
                # can name his school or position.
                unconfirmed = not players and bool(rosters.name_candidates(author))
                if tess and ((not (strong or weak) and tied) or unconfirmed):
                    photos = [media[k]["url"] for k in t.get("attachments", {}).get("media_keys", [])
                              if k in media and media[k].get("type") == "photo" and media[k].get("url")]
                    img_text = " ".join(ocr_image(u, tess) for u in photos[:4])
                    ocr_count += len(photos[:4])
                    if img_text:
                        screenshot = is_portal_screenshot(img_text)
                        if unconfirmed:
                            players = rosters.match(author, f"{text} {img_text}")
                            tied = tied or bool(players)
                        if screenshot or STRONG.search(img_text) or WEAK.search(img_text):
                            strong = strong or screenshot or bool(STRONG.search(img_text))
                            weak = weak or bool(WEAK.search(img_text))
                            text = f"{text}\n[image text] {img_text[:400]}"
                            via_ocr = True
                if not (strong or weak):
                    continue
                if not players and not strong:
                    continue  # weak wording from an unknown account: probably a recruit
                if not tied:
                    continue  # portal post from someone with no visible tie to this school
                found[t["id"]] = {
                    "id": t["id"],
                    "school_id": players[0]["school_id"] if players else s["id"],
                    "created_at": t.get("created_at", ""),
                    "username": author.get("username"), "author_name": author.get("name"),
                    "text": redact(text), "url": f'https://x.com/{author.get("username", "i")}/status/{t["id"]}',
                    "players": [f'{p["name"]} ({p["school_id"]}, {p["position"]})' for p in players],
                    "found_via": (f"teammate:@{handle}" if t.get("author_id") != uid else "timeline")
                                 + (" +screenshot" if screenshot else " +ocr" if via_ocr else ""),
                    "signal": "strong" if strong else "weak",
                    **({"tagged": True} if tagged else {}),  # author isn't the player; don't save their handle
                }

    # Save new posts, and the handles of roster-matched authors.
    new_handles = []
    known = set(rosters.by_handle)
    for r in found.values():
        u = (r["username"] or "").lower()
        if r["players"] and u and u not in known and len(r["players"]) == 1 and not r.get("tagged"):
            name = r["players"][0].split(" (")[0]
            new_handles.append([r["school_id"], name, r["username"], "", f"auto: teammate_scan {dt.date.today()}"])
            known.add(u)
    with POSTS.open("a", encoding="utf-8") as f:
        for r in found.values():
            f.write(post_line(r))
    if new_handles:
        save_handles(new_handles)
    save_updates(updates)
    STATE.write_text(json.dumps(state, indent=1))
    for u in sorted(updates, key=lambda u: u["created_at"]):
        print(f'[{u["school_id"]}] {u["created_at"][:10]} {u["type"]:<13} {u["name"]} -> {u["school"] or "?"}  {u["url"]}')
    print(f"{len(updates)} offers/commitments found")

    print(f"\n{read} posts read, {ocr_count} images OCR'd, {len(found)} new portal-like posts, {len(new_handles)} new handles saved")
    for r in sorted(found.values(), key=lambda r: (r["school_id"], r["created_at"])):
        who = ", ".join(r["players"]) or "not on roster (school named in bio/post)"
        print(f'\n[{r["school_id"]}] {r["created_at"][:10]} {r["signal"]:<6} @{r["username"]} -> {who}  ({r["found_via"]})')
        print(f'  {r["text"][:180]!r}\n  {r["url"]}')
    return 0


if __name__ == "__main__":
    sys.exit(main())
