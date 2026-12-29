"""Turn saved posts into the tracker: one row per player.

  py build_tracker.py
Writes data/tracker.csv and docs/index.html (the GitHub Pages site). No API calls.

Status per player:
  In portal   at least one post uses portal wording ("strong")
  Likely      only recruiting wording ("Recruitment 100% open", "years of eligibility")
data/overrides.csv lets you change a status or add players the search can't find.
  status = confirmed | not_portal | committed     (note = new school for committed)
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import re
from pathlib import Path

from colleges import Colleges
from player_updates import read_updates, school_in_image, school_named, tidy_school
from x_search import DATA, known_handles, load_aggregators, load_watchlist, read_posts, redact, tagged_players

ROOT = Path(__file__).resolve().parent
DOCS = ROOT / "docs"
OVERRIDES = DATA / "overrides.csv"
FIELDS = ["status", "school", "name", "position", "class_year", "first_seen", "x_handle", "evidence", "posts", "note",
          "committed_to", "offers", "games", "stats", "all_conference"]


def parse_player(s: str) -> tuple[str, str]:
    """'Kai Bonner (etbu, FS)' -> ('Kai Bonner', 'etbu')."""
    m = re.match(r"(.+?) \((\w+),", s)
    return (m.group(1), m.group(2)) if m else (s, "")


FIRST_PERSON = re.compile(r"\b(i|i'm|i’m|im|i've|i’ve|my|me)\b", re.I)
PAST = r"(?:previously|formerly|former|transferred from|used to|originally|began (?:his|my) career)"


def not_own_announcement(text: str, aliases: list[str]) -> str:
    """Why a post from a non-roster account isn't a current player's own portal post, or ''.
    It must be first person and name the school other than as a past school."""
    if not FIRST_PERSON.search(text):
        return "third-person news about someone not on the roster"
    current = False
    for a in aliases:
        for m in re.finditer(re.escape(a), text, re.I):
            before = text[max(0, m.start() - 60):m.start()]
            if not re.search(PAST + r"\W+(?:\w+\W+){0,5}$", before, re.I):
                current = True
    return "" if current else "doesn't name the school as a current one"


def named_only_as_past(text: str, aliases: list[str]) -> bool:
    """True when the post names the school, but every time as a past one ("Previously UMHB")."""
    hits = [m for a in aliases for m in re.finditer(re.escape(a), text, re.I)]
    return bool(hits) and all(
        re.search(PAST + r"\W+(?:\w+\W+){0,5}$", text[max(0, m.start() - 60):m.start()], re.I) for m in hits)


def post_date(url: str) -> str:
    """YYYY-MM-DD an X post was made, from the ID in its link (IDs encode their time)."""
    m = re.search(r"/status/(\d+)", url or "")
    if not m:
        return ""
    ms = (int(m.group(1)) >> 22) + 1288834974657
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%Y-%m-%d")


def same_post(a: dict, b: dict) -> bool:
    """True if two posts open with the same text (a repost of a deleted announcement)."""
    norm = lambda p: re.sub(r"https?://\S+|\W+", "", (p.get("text") or "").lower())[:80]
    return bool(norm(a)) and norm(a) == norm(b)


def load_overrides() -> list[dict]:
    if not OVERRIDES.exists():
        with OVERRIDES.open("w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(["school_id", "name", "status", "note", "url"])
        return []
    with OVERRIDES.open(newline="", encoding="utf-8") as f:
        return [r for r in csv.DictReader(f) if r.get("name")]


def build() -> list[dict]:
    school_list = json.loads((ROOT / "schools.json").read_text(encoding="utf-8"))["schools"]
    schools = {s["id"]: s["name"] for s in school_list}
    aliases = {s["id"]: s["aliases"] + [s["name"]] for s in school_list}
    skipped = []
    watch = load_watchlist()
    roster = {(p["school_id"], p["name"].lower()): p for p in watch}
    # Last season's roster, for players a school left off this season's page (build_watchlist.py).
    prev_path = DATA / "roster_prev.csv"
    if prev_path.exists():
        with prev_path.open(encoding="utf-8") as f:
            prev = {(p["school_id"], p["name"].lower()): p for p in csv.DictReader(f)}
    else:
        prev = {}
    handles = known_handles(watch)
    aggs = {a.lower() for a in load_aggregators()}
    unmatched = []
    posts = read_posts()
    # Only this portal cycle: posts since Aug 1 of the current season. Older posts are from a
    # player's earlier transfer (e.g. Eric Simpson leaving Campbell in 2025).
    today = dt.date.today()
    season_start = f"{today.year if today.month >= 8 else today.year - 1}-08-01"
    posts = [p for p in posts if (p.get("created_at") or "9999") >= season_start]

    # Non-roster accounts that, in any post, name the school only as a past one. Their other
    # posts don't make them a current player either: Jordan Daniel (Alcorn State, "Previously
    # UMHB") later posted "film from my time at UMHB… #TransferPortal".
    past_school = {((p.get("username") or "").lower(), p["school_id"]) for p in posts
                   if named_only_as_past(p.get("text", ""), aliases.get(p["school_id"], []))}

    players: dict[tuple[str, str], dict] = {}
    for post in posts:
        names = [parse_player(p) for p in post.get("players", [])]
        if not names:  # a news/edits account: credit the known players it @-mentions
            names = [parse_player(p) for p in tagged_players(post.get("text", ""), handles)]
        tag_handle = ""
        if not names and (post.get("username") or "").lower() in aggs:
            # Aggregator post about a player we don't know yet: list them under the @handle
            # it tags (add their name via handles_manual.csv), or skip it if it tags no one.
            tags = [h for h in re.findall(r"@(\w{1,15})", post.get("text", "")) if h.lower() not in aggs]
            if not tags:
                unmatched.append(post)
                continue
            tag_handle = tags[0]
            names = [(f"@{tag_handle}", post["school_id"])]
        if not names:
            # Portal post from someone not on a roster (e.g. a player missing from the scraped
            # roster). Keep it under their X name only if it reads like the player's own
            # announcement and names the school as their current one. A journalist's post about
            # AJ Williams III leaving New Mexico State, "having previously played for
            # Mary Hardin-Baylor", is neither.
            why = not_own_announcement(post.get("text", ""), aliases.get(post["school_id"], []))
            if not why and ((post.get("username") or "").lower(), post["school_id"]) in past_school:
                why = "another of this account's posts names the school as a past one"
            if why:
                skipped.append((post, why))
                continue
            names = [(post.get("author_name") or post.get("username") or "?", post["school_id"])]
        signal = post.get("signal", "strong")  # x_search only saves posts with portal wording
        for name, sid in names:
            sid = sid or post["school_id"]
            key = (sid, name.lower())
            row = players.setdefault(key, {"school_id": sid, "name": name, "strong": False, "posts": [], "handles": set()})
            row["strong"] |= signal == "strong"
            row["posts"].append(post)
            # Only the player's own account counts as their handle, not agencies or teammates.
            if tag_handle:
                row["handles"].add(tag_handle)
            elif post.get("username") and not post.get("tagged") and name.lower().split()[-1] in (post.get("author_name") or "").lower():
                row["handles"].add(post["username"])

    for o in load_overrides():
        key = (o["school_id"], o["name"].lower())
        row = players.setdefault(key, {"school_id": o["school_id"], "name": o["name"], "strong": False, "posts": [], "handles": set()})
        row["override"] = o

    # Offers and commitments players announced this season (found by teammate_scan.py).
    colleges = Colleges()  # one spelling per college
    news: dict[tuple[str, str], list[dict]] = {}
    for u in sorted(read_updates(), key=lambda u: u.get("created_at", "")):
        if (u.get("created_at") or "") >= season_start:
            # Read the school from the post again, so offers saved by an older version of the
            # rules pick up later fixes. A school read from the graphic is kept as it is.
            # The graphic's saved text is re-read the same way when the post doesn't name it.
            in_post = colleges.name(school_named(u.get("text", "")))
            if in_post.startswith("@"):
                in_post = colleges.tagged(u["text"]) or in_post
            in_image = ""
            if u.get("image_text") and (not in_post or in_post.startswith("@")):
                in_image = school_in_image(u["image_text"], aliases.get(u["school_id"], []), u.get("name", ""))
            if u.get("school_from") == "manual":
                pass  # corrected by hand in player_updates.jsonl
            elif in_post and not in_post.startswith("@"):
                u["school"] = in_post
            elif in_image:
                u["school"] = in_image
            elif u.get("school_from") != "image":
                u["school"] = in_post or u.get("school", "")
            u["school"] = colleges.name(tidy_school(u["school"]))
            news.setdefault((u["school_id"], u["name"].lower()), []).append(u)

    out = []
    for (sid, lname), r in players.items():
        o = r.get("override", {})
        mine = news.get((sid, lname), [])
        commit = next((u for u in reversed(mine) if u["type"] == "commit"), None)  # latest
        offers, seen_schools = [], set()
        for u in mine:
            key = (u["school"] or u["url"]).lower()
            if u["type"] != "commit" and key not in seen_schools:
                seen_schools.add(key)
                offers.append(u)
        status = {"confirmed": "In portal", "not_portal": "", "committed": "Committed"}.get(o.get("status", ""), None)
        if status is None or (commit and o.get("status") == "confirmed"):
            status = "Committed" if commit else "In portal" if r["strong"] else "Likely"
        if not status:
            continue  # you marked it as not a portal entry
        ps = sorted(r["posts"], key=lambda p: p.get("created_at", ""))
        p = roster.get((sid, lname), {})
        if not p and (sid, lname) in prev:
            old = prev[(sid, lname)]
            # Last season's class, said as such: it's a year out of date.
            p = dict(old, class_year=f'{old["class_year"]} on {old["handle_source"]}' if old.get("class_year") else old["handle_source"])
        own = [x for x in ps if x.get("username") in r["handles"]] or ps
        # Quote the player's first portal-worded post if there is one, else their first post.
        own = [x for x in own if x.get("signal", "strong") == "strong"] + [x for x in own if x.get("signal", "strong") != "strong"]
        if own:
            # Players often delete an announcement and repost it fixed, which leaves the first
            # link dead (Javonte Motley, Dec 4). Use the latest near-identical copy instead.
            first = own[0]
            copies = [x for x in ps if x.get("username") == first.get("username") and same_post(x, first)]
            own[0] = max(copies, key=lambda x: x.get("created_at", ""), default=first)
        out.append({
            "status": status,
            "school": schools.get(sid, sid),
            "name": r["name"],
            "position": p.get("position", ""),
            "class_year": p.get("class_year", "") or ("not on roster" if not p else ""),
            "first_seen": (ps[0].get("created_at", "")[:10] if ps else post_date(o.get("url", ""))),
            "x_handle": ", ".join(sorted(r["handles"])) or p.get("x_handle", "") or next(
                (k["x_handle"] for k in handles.values() if k["school_id"] == sid and k["name"].lower() == lname), ""),
            "evidence": own[0]["url"] if own else o.get("url", ""),
            "evidence_text": redact(own[0]["text"])[:220] if own else "",
            "posts": len(ps),
            "note": o.get("note", "") if o.get("status") != "confirmed" or not commit else "",
            "committed_to": (commit["school"] or "see post") if commit else "",
            "commit_url": commit["url"] if commit else "",
            "commit_date": commit["created_at"][:10] if commit else "",
            "offer_list": offers,
            "offers": "; ".join(f'{u["school"] or "?"}{" (walk-on)" if u["type"] == "walk-on offer" else ""}' for u in offers),
        })
    add_stats_and_honors(out, {v: k for k, v in schools.items()})
    out.sort(key=lambda r: r["first_seen"] or "0000", reverse=True)  # newest first
    for p, why in skipped:
        print(f"Skipped non-roster post ({why}): {p['url']}")
    for p in unmatched:
        print(f"Aggregator post with no known player or tag (add the player to handles_manual.csv): {p['url']}")
    return out


POS_GROUPS = [  # roster positions are written many ways ("Running Back", "RB", "DE", "K/P")
    ("QB", r"\bQB\b|QUARTERBACK"),
    ("RB", r"\b(RB|HB|FB)\b|RUNNING|HALFBACK|FULLBACK"),
    ("WR", r"\bWR\b|RECEIVER|SLOT"),
    ("TE", r"\bTE\b|TIGHT"),
    ("OL", r"\b(OL|OT|OG|C|T|G|IOL)\b|OFFENSIVE LINE|GUARD|CENTER|TACKLE(?!.*DEF)"),
    ("DL", r"\b(DL|DT|DE|NT|EDGE)\b|DEFENSIVE (LINE|END|TACKLE)|NOSE"),
    ("LB", r"\b(LB|ILB|OLB|MLB)\b|LINEBACKER"),
    ("DB", r"\b(DB|CB|S|FS|SS|NB)\b|CORNER|SAFETY|DEFENSIVE BACK|NICKEL"),
    ("K/P", r"\b(K|P|LS|PK)\b|KICK|PUNT|SNAPPER"),
]


def pos_group(position: str) -> str:
    pos = (position or "").upper()
    return next((g for g, rx in POS_GROUPS if re.search(rx, pos)), "")


HONOR_RANK = {"First Team": 1, "Second Team": 2, "Third Team": 3, "Fourth Team": 4, "Honorable Mention": 5}


def add_stats_and_honors(rows: list[dict], school_ids: dict[str, str]) -> None:
    """Season stats and games played (player_stats.py) and all-conference picks
    (all_conference.py) for each tracker row. Both files are optional."""
    import all_conference
    import player_stats
    stats = player_stats.load()
    picks = [dict(h, src="ASC") for h in all_conference.load()] + \
            [dict(h, src="D3") for h in all_conference.load(all_conference.D3_FILE)] + \
            [dict(h, src="AA") for h in all_conference.load(all_conference.AA_FILE)]
    for r in rows:
        sid = school_ids.get(r["school"], "")
        r["school_id"] = sid
        r["pos_group"] = pos_group(r["position"])
        line = player_stats.find(stats, sid, r["name"]) if not r["name"].startswith("@") else {}
        r["games"] = line.get("gp", 0) if line else 0
        r["stats"] = player_stats.summary(line, r["position"]) if line else ""
        r["stats_detail"] = {k: v for k, v in line.items() if isinstance(v, dict)}
        r["stats_url"] = stats.get("schools", {}).get(sid, {}).get("url", "")
        r["stats_season"] = stats.get("season", "")
        honors = sorted(all_conference.honors_for(picks, r["school"], r["name"]),
                        key=lambda h: (-int(h["year"]), HONOR_RANK.get(h["team"], 0)))
        r["honors"] = [{k: h[k] for k in ("year", "team", "unit", "position", "school", "url", "src")}
                       for h in honors]
        r["all_conference"] = "; ".join(
            f'{h["year"]} ' + {"D3": "D3football.com All-Region ", "AA": "D3football.com All-America "}.get(h["src"], "")
            + h["team"] + (f' {h["unit"]}' if h["unit"] else "") for h in honors)


def write_csv(rows: list[dict]) -> None:
    with (DATA / "tracker.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def write_html(rows: list[dict]) -> None:
    """docs/index.html: tracker_template.html with the players embedded as JSON. The page
    filters, sorts and expands rows in the browser; nothing is loaded from elsewhere."""
    DOCS.mkdir(exist_ok=True)
    import all_conference
    span = lambda ys: f"{min(ys)}–{max(ys)}" if ys else ""
    asc_years = {int(r["year"]) for r in all_conference.load()}
    d3_years = {int(r["year"]) for r in all_conference.load(all_conference.D3_FILE)}
    aa_years = {int(r["year"]) for r in all_conference.load(all_conference.AA_FILE)}
    players = []
    for i, r in enumerate(rows):
        players.append({
            "id": i, "st": r["status"], "sc": r["school"], "n": r["name"], "pos": r["position"],
            "g": r.get("pos_group", ""), "cls": r["class_year"], "seen": r["first_seen"],
            "h": [h.strip() for h in r["x_handle"].split(",") if h.strip()],
            "post": r["evidence"], "q": r["evidence_text"], "note": r["note"],
            "ct": r["committed_to"], "cu": r["commit_url"], "cd": r["commit_date"],
            "off": [{"s": u["school"], "u": u["url"], "w": u["type"] == "walk-on offer"} for u in r["offer_list"]],
            "gp": r.get("games", 0), "stl": r.get("stats", ""), "sd": r.get("stats_detail", {}),
            "su": r.get("stats_url", ""),
            "hon": [{"y": int(h["year"]), "t": h["team"], "unit": h["unit"], "pos": h["position"], "sch": h["school"],
                     "u": h["url"], "src": h.get("src", "ASC")} for h in r.get("honors", [])],
        })
    data = {
        "updated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "season": next((r["stats_season"] for r in rows if r.get("stats_season")), ""),
        "honor_years": span(asc_years), "region_years": span(d3_years), "aa_years": span(aa_years),
        "players": players,
    }
    # "</" can't appear inside a <script> block; JSON allows "<\/".
    blob = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    page = (ROOT / "tracker_template.html").read_text(encoding="utf-8").replace("/*DATA*/", blob)
    (DOCS / "index.html").write_text(page, encoding="utf-8")


def main() -> None:
    rows = build()
    write_csv(rows)
    write_html(rows)
    by = {}
    for r in rows:
        by.setdefault(r["status"], 0)
        by[r["status"]] += 1
    print(f"{len(rows)} players: " + ", ".join(f"{v} {k}" for k, v in by.items()))


if __name__ == "__main__":
    main()
