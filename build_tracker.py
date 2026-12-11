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
import html
import json
import re
from pathlib import Path

from player_updates import read_updates, school_in_image, school_named, tidy_school
from x_search import DATA, known_handles, load_aggregators, load_watchlist, read_posts, redact, tagged_players

ROOT = Path(__file__).resolve().parent
DOCS = ROOT / "docs"
OVERRIDES = DATA / "overrides.csv"
FIELDS = ["status", "school", "name", "position", "class_year", "first_seen", "x_handle", "evidence", "posts", "note",
          "committed_to", "offers"]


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
            elif post.get("username") and name.lower().split()[-1] in (post.get("author_name") or "").lower():
                row["handles"].add(post["username"])

    for o in load_overrides():
        key = (o["school_id"], o["name"].lower())
        row = players.setdefault(key, {"school_id": o["school_id"], "name": o["name"], "strong": False, "posts": [], "handles": set()})
        row["override"] = o

    # Offers and commitments players announced this season (found by teammate_scan.py).
    news: dict[tuple[str, str], list[dict]] = {}
    for u in sorted(read_updates(), key=lambda u: u.get("created_at", "")):
        if (u.get("created_at") or "") >= season_start:
            # Read the school from the post again, so offers saved by an older version of the
            # rules pick up later fixes. A school read from the graphic is kept as it is.
            # The graphic's saved text is re-read the same way when the post doesn't name it.
            in_post = school_named(u.get("text", ""))
            in_image = ""
            if u.get("image_text") and (not in_post or in_post.startswith("@")):
                in_image = school_in_image(u["image_text"], aliases.get(u["school_id"], []), u.get("name", ""))
            if in_post and not in_post.startswith("@"):
                u["school"] = in_post
            elif in_image:
                u["school"] = in_image
            elif u.get("school_from") != "image":
                u["school"] = in_post or u.get("school", "")
            u["school"] = tidy_school(u["school"])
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
    out.sort(key=lambda r: r["first_seen"] or "0000", reverse=True)  # newest first
    for p, why in skipped:
        print(f"Skipped non-roster post ({why}): {p['url']}")
    for p in unmatched:
        print(f"Aggregator post with no known player or tag (add the player to handles_manual.csv): {p['url']}")
    return out


def write_csv(rows: list[dict]) -> None:
    with (DATA / "tracker.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def write_html(rows: list[dict]) -> None:
    DOCS.mkdir(exist_ok=True)
    e = html.escape
    schools = sorted({r["school"] for r in rows})
    counts = {s: sum(1 for r in rows if r["school"] == s) for s in schools}
    chips = "".join(f'<button data-s="{e(s)}">{e(s)} <span>{counts[s]}</span></button>' for s in schools)
    body = []
    for r in rows:
        cls = {"In portal": "in", "Likely": "likely", "Committed": "done"}.get(r["status"], "")
        handle = " ".join(f'<a href="https://x.com/{e(h.strip())}">@{e(h.strip())}</a>' for h in r["x_handle"].split(",") if h.strip())
        quote = f'<div class="q">{e(r["evidence_text"])}</div>' if r["evidence_text"] else ""
        link = f'<a href="{e(r["evidence"])}">post</a>' if r["evidence"] else ""
        offer_links = ", ".join(
            f'<div><a href="{e(u["url"])}">{e(u["school"] or "offer (see post)")}</a>'
            f'{' <span class="sub">walk-on</span>' if u["type"] == "walk-on offer" else ""}</div>'
            for u in r["offer_list"])
        commit = (f' · <a href="{e(r["commit_url"])}">committed to {e(r["committed_to"])}</a> ({e(r["commit_date"])})'
                  if r["committed_to"] else "")
        body.append(
            f'<tr data-s="{e(r["school"])}"><td><span class="st {cls}">{e(r["status"])}</span></td>'
            f'<td><b>{e(r["name"])}</b><div class="sub">{e(r["position"])} · {e(r["class_year"])} {handle}</div>{quote}</td>'
            f'<td>{e(r["school"])}</td><td class="num">{e(r["first_seen"])}</td>'
            f'<td class="offers">{offer_links or '<span class="sub">–</span>'}</td>'
            f'<td>{link}{commit}{(" · " + e(r["note"])) if r["note"] else ""}</td></tr>')
    updated = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    n_in = sum(r["status"] == "In portal" for r in rows)
    n_likely = sum(r["status"] == "Likely" for r in rows)
    n_done = sum(r["status"] == "Committed" for r in rows)
    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ASC Football Transfer Portal Tracker</title>
<style>
:root{{--bg:#fbfaf8;--fg:#1d1c1a;--mut:#6b6862;--line:#e6e3dd;--card:#fff;--in:#b4441c;--likely:#a07a12;--done:#2f6f4f}}
@media (prefers-color-scheme:dark){{:root{{--bg:#161514;--fg:#ecebe8;--mut:#9c9891;--line:#2c2a27;--card:#1e1d1b;--in:#f08a5d;--likely:#e3c15a;--done:#7cc4a0}}}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--fg);font:15px/1.45 system-ui,-apple-system,Segoe UI,sans-serif}}
main{{max-width:1040px;margin:0 auto;padding:32px 20px 60px}}h1{{font-size:26px;margin:0 0 4px;letter-spacing:-.01em}}
.lede{{color:var(--mut);margin:0 0 20px}}.stats{{display:flex;gap:28px;margin:0 0 20px}}.stats b{{display:block;font-size:28px;font-variant-numeric:tabular-nums}}
.stats span{{color:var(--mut);font-size:13px}}.chips{{display:flex;flex-wrap:wrap;gap:8px;margin:0 0 16px}}
button{{font:inherit;font-size:13px;border:1px solid var(--line);background:var(--card);color:var(--fg);border-radius:999px;padding:5px 12px;cursor:pointer}}
button span{{color:var(--mut)}}button.on{{border-color:var(--fg)}}
table{{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden}}
th,td{{text-align:left;padding:12px 14px;border-bottom:1px solid var(--line);vertical-align:top}}th{{font-size:12px;color:var(--mut);font-weight:600;text-transform:uppercase;letter-spacing:.04em}}
tr:last-child td{{border-bottom:0}}.sub{{color:var(--mut);font-size:13px}}.q{{color:var(--mut);font-size:13px;margin-top:6px;max-width:520px}}
.offers{{font-size:13px;min-width:140px}}.offers div+div{{margin-top:4px}}.num{{font-variant-numeric:tabular-nums;white-space:nowrap}}a{{color:inherit}}
.st{{font-size:12px;font-weight:600;white-space:nowrap}}.st.in{{color:var(--in)}}.st.likely{{color:var(--likely)}}.st.done{{color:var(--done)}}
footer{{color:var(--mut);font-size:13px;margin-top:20px}}
@media (max-width:640px){{th:nth-child(3),td:nth-child(3),th:nth-child(4),td:nth-child(4){{display:none}}}}
</style></head><body><main>
<h1>ASC Football Transfer Portal Tracker</h1>
<p class="lede">American Southwest Conference football players who have announced a transfer-portal entry on X.</p>
<div class="stats"><div><b>{n_in}</b><span>In portal</span></div><div><b>{n_likely}</b><span>Likely (recruiting post)</span></div><div><b>{n_done}</b><span>Committed</span></div><div><b>{len(rows)}</b><span>Total</span></div></div>
<div class="chips"><button class="on" data-s="">All <span>{len(rows)}</span></button>{chips}</div>
<table><thead><tr><th>Status</th><th>Player</th><th>School</th><th>Seen</th><th>Offers</th><th>Source</th></tr></thead>
<tbody>{"".join(body)}</tbody></table>
<footer>Updated {updated}. "Likely" means the player's post used recruiting language (e.g. "recruitment open") but didn't say "portal". Offers and commitments come from the players' own posts. Phone numbers and emails are removed from quoted posts.</footer>
</main>
<script>
document.querySelectorAll('.chips button').forEach(b=>b.onclick=()=>{{
  document.querySelectorAll('.chips button').forEach(x=>x.classList.toggle('on',x===b));
  document.querySelectorAll('tbody tr').forEach(r=>r.hidden=b.dataset.s&&r.dataset.s!==b.dataset.s);
}});
</script></body></html>"""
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
