"""Search X for ASC football transfer-portal posts.

Usage:
  py x_search.py                          # recent search (last 7 days); daily mode
  py x_search.py --archive --start 2024-11-01 --end 2025-06-01 --max-posts 100
  py x_search.py --dry-run                # print the queries, no API calls

Reads X_BEARER_TOKEN from .env (or the environment); the token is never printed.
Results are added to data/x_posts.jsonl (duplicates skipped by post ID) and matched
against data/watchlist.csv. X bills per post returned, so --max-posts caps the spend.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
POSTS = DATA / "x_posts.jsonl"
STATE = DATA / "x_state.json"
API = "https://api.x.com/2/tweets/search/"
EST_COST_PER_POST = 0.005  # reported pay-per-use read rate; check the Developer Console

PHONE_RE = re.compile(
    r"(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}"
    r"|\b\d{3}[\s.-]\d{3}[\s.-]\d{3}\b")  # also mistyped 9-digit numbers like 817-808-347
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def post_line(r: dict) -> str:
    """One saved post as a JSON line. Unicode line/paragraph separators (U+2028/U+2029, common
    in long X posts) are escaped, so nothing reading the file can mistake them for line breaks."""
    return json.dumps(r, ensure_ascii=False).replace("\u2028", "\\u2028").replace("\u2029", "\\u2029") + "\n"


def read_posts() -> list[dict]:
    """All saved posts. Splits on real newlines only, never on other Unicode line breaks."""
    if not POSTS.exists():
        return []
    return [json.loads(l) for l in POSTS.read_text(encoding="utf-8").split("\n") if l.strip()]


def redact(text: str) -> str:
    """Strip phone numbers and emails players put in recruiting posts. The repo may be public."""
    return PHONE_RE.sub("[phone]", EMAIL_RE.sub("[email]", text or ""))


PORTAL_TERMS = [
    '"transfer portal"', '"entered the portal"', '"entering the portal"',
    '"enter the portal"', '"in the portal"', "#TransferPortal",
]
MAX_QUERY_LEN = 512


def token() -> str:
    tok = os.environ.get("X_BEARER_TOKEN", "")
    env = ROOT / ".env"
    if not tok and env.exists():
        m = re.search(r"^\s*X_BEARER_TOKEN\s*=\s*['\"]?([^'\"\s]+)", env.read_text(encoding="utf-8-sig"), re.M)
        tok = m.group(1) if m else ""
    if not tok:
        sys.exit("No X_BEARER_TOKEN found in .env or the environment.")
    return urllib.parse.unquote(tok)


AGGREGATORS = DATA / "aggregators.csv"


def load_aggregators() -> list[str]:
    """News/edits/agency accounts that post portal news (data/aggregators.csv)."""
    if not AGGREGATORS.exists():
        return []
    with AGGREGATORS.open(newline="", encoding="utf-8") as f:
        return [r["x_handle"].strip().lstrip("@") for r in csv.DictReader(f) if r.get("x_handle", "").strip()]


def build_queries(schools: list[dict], handles: dict[str, list[str]], aggregators: list[str] | None = None) -> list[tuple[str, str]]:
    """Per school: one query on school names / team accounts, one on news-aggregator
    accounts that name the school, plus queries on the players' own accounts. Most
    players never name their school in a portal post; it's only in their bio, which
    X search ignores. So their own accounts must be searched."""
    portal = "(" + " OR ".join(PORTAL_TERMS) + ")"
    out = []
    for s in schools:
        aliases = [f'"{a}"' if " " in a or "-" in a else a for a in s["aliases"]]
        names = list(aliases)
        for h in s.get("team_x", []):
            names += [f"from:{h}", f"@{h}"]
        q = f'{portal} ({" OR ".join(names)}) -is:retweet'
        if len(q) > MAX_QUERY_LEN:
            sys.exit(f"Query for {s['name']} is {len(q)} chars (limit {MAX_QUERY_LEN}); trim its aliases.")
        out.append((s["id"], q))
        # Aggregators: any post with the word "portal" that names this school. Search returns
        # only matching posts, so a busy national account costs only its ASC posts.
        batch: list[str] = []
        for h in (aggregators or []) + [""]:
            trial = batch + [f"from:{h}"] if h else batch
            q = f'portal ({" OR ".join(trial)}) ({" OR ".join(aliases)}) -is:retweet'
            if h and len(q) <= MAX_QUERY_LEN:
                batch = trial
                continue
            if batch:
                out.append((s["id"], f'portal ({" OR ".join(batch)}) ({" OR ".join(aliases)}) -is:retweet'))
            batch = [f"from:{h}"] if h else []
        # Player accounts, packed as many per query as the length limit allows.
        batch: list[str] = []
        for h in handles.get(s["id"], []) + [""]:
            trial = batch + [f"from:{h}"] if h else batch
            q = f'{portal} ({" OR ".join(trial)}) -is:retweet'
            if h and len(q) <= MAX_QUERY_LEN:
                batch = trial
                continue
            if batch:
                out.append((s["id"], f'{portal} ({" OR ".join(batch)}) -is:retweet'))
            batch = [f"from:{h}"] if h else []
    return out


def post_age_days(post_id: str) -> float:
    """Age of an X post from its ID (IDs encode their creation time)."""
    created_ms = (int(post_id) >> 22) + 1288834974657
    return (time.time() * 1000 - created_ms) / 86_400_000


def qkey(sid: str, q: str) -> str:
    """State key for a query: stays the same when other queries are added or removed."""
    return f"{sid}:{hashlib.sha1(q.encode()).hexdigest()[:12]}"


def player_handles(roster: list[dict]) -> dict[str, list[str]]:
    """Known player X handles per school: watchlist plus handles_manual.csv."""
    out: dict[str, set[str]] = {}
    for p in roster:
        if p.get("x_handle"):
            out.setdefault(p["school_id"], set()).add(p["x_handle"])
    manual = DATA / "handles_manual.csv"
    if manual.exists():
        with manual.open(newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if r.get("x_handle"):
                    out.setdefault(r["school_id"], set()).add(r["x_handle"].lstrip("@"))
    return {k: sorted(v, key=str.lower) for k, v in out.items()}


def call_api(path: str, params: dict) -> dict:
    """GET any X API v2 path, e.g. 'users/by/username/x'. Token is read from .env."""
    return _get("https://api.x.com/2/" + path, params, token(), path)


def call(endpoint: str, params: dict, tok: str) -> dict:
    return _get(API + endpoint, params, tok, endpoint)


def _get(base: str, params: dict, tok: str, endpoint: str) -> dict:
    url = base + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {tok}", "User-Agent": "asc-portal-monitor/0.1"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "ignore")[:400]
            if e.code == 429 and attempt < 2:
                reset = int(e.headers.get("x-rate-limit-reset", time.time() + 60))
                wait = max(5, min(900, reset - int(time.time())))
                print(f"  rate limited; waiting {wait}s")
                time.sleep(wait)
                continue
            raise SystemExit(f"X API error {e.code} on {endpoint}: {body}")
    return {}


def load_watchlist() -> list[dict]:
    path = DATA / "watchlist.csv"
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def known_handles(roster: list[dict]) -> dict[str, dict]:
    """lowercased X handle -> player, from the watchlist plus handles_manual.csv
    (manual players who aren't on a roster still count)."""
    out = {p["x_handle"].lower(): p for p in roster if p.get("x_handle")}
    manual = DATA / "handles_manual.csv"
    if manual.exists():
        by_name = {(p["school_id"], p["name"].lower()): p for p in roster}
        with manual.open(newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                h = r.get("x_handle", "").lstrip("@").lower()
                if h:
                    hit = by_name.get((r["school_id"], r["name"].lower()))
                    out[h] = dict(hit, x_handle=hit.get("x_handle") or r["x_handle"].lstrip("@")) if hit else {
                        "school_id": r["school_id"], "name": r["name"], "position": "?", "x_handle": r["x_handle"].lstrip("@")}
    return out


def tagged_players(text: str, handles: dict[str, dict]) -> list[str]:
    """Known players @-mentioned in a post, e.g. a news account's "PORTAL NEWS: ... @Porterjr2Jr".
    Returns 'Name (school_id, POS)' strings like match_players."""
    out = []
    for h in re.findall(r"@(\w{1,15})", text or ""):
        p = handles.get(h.lower())
        if p:
            s = f'{p["name"]} ({p["school_id"]}, {p["position"]})'
            if s not in out:
                out.append(s)
    return out


NAME_SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "v"}


def name_parts(name: str) -> list[str]:
    """'Eric Hicks, Jr.' -> ['eric', 'hicks']. Suffixes are dropped so 'Jr' never counts as a
    last name (it matched 'Eric Tonche Jr' to Eric Hicks, Jr.). Apostrophes are ignored."""
    parts = re.findall(r"[a-z]+", re.sub(r"['’`]", "", name.lower()))
    while len(parts) > 2 and parts[-1] in NAME_SUFFIXES:
        parts.pop()
    return parts


def first_last_in(name: str, words: set[str]) -> bool:
    """True if the player's first and last names both appear as words."""
    parts = name_parts(name)
    return len(parts) > 1 and parts[-1] not in NAME_SUFFIXES and parts[0] in words and parts[-1] in words


def match_players(text: str, author: dict, school_id: str, roster: list[dict], handles: dict[str, dict] | None = None) -> list[str]:
    """Watchlist players whose full name appears in the post or the author's name/bio.
    If none, known players the post @-mentions (news and edits accounts tag the player)."""
    hay = " ".join([text, author.get("name", ""), author.get("description", "")]).lower()
    words = set(re.findall(r"[a-z]+", re.sub(r"['’`]", "", hay)))
    handle = author.get("username", "").lower()
    hits = []
    for p in roster:
        # Full name in the text, or first + last name as separate words: "Adrian (AP) Porter jr".
        named = p["name"].lower() in hay or first_last_in(p["name"], words)
        if p["name"] and (named or (p["x_handle"] and p["x_handle"].lower() == handle)):
            hits.append(f'{p["name"]} ({p["school_id"]}, {p["position"]}){"" if p["school_id"] == school_id else " *other school*"}')
    if not hits and handles:
        hits = tagged_players(text, handles)
    return hits


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # emoji-safe on Windows consoles
    ap = argparse.ArgumentParser()
    ap.add_argument("--archive", action="store_true", help="full-archive search instead of the last 7 days")
    ap.add_argument("--start", help="YYYY-MM-DD (archive mode)")
    ap.add_argument("--end", help="YYYY-MM-DD (archive mode)")
    ap.add_argument("--max-posts", type=int, default=100, help="stop after this many posts in total (cost cap)")
    ap.add_argument("--school", help="only search this school id from schools.json")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    schools = json.loads((ROOT / "schools.json").read_text(encoding="utf-8"))["schools"]
    if a.school:
        schools = [s for s in schools if s["id"] == a.school]
    roster = load_watchlist()
    handles = known_handles(roster)
    queries = build_queries(schools, player_handles(roster), load_aggregators())
    if a.dry_run:
        for sid, q in queries:
            print(f"[{sid}] ({len(q)} chars) {q}\n")
        return 0

    tok = token()
    DATA.mkdir(exist_ok=True)
    seen = set()
    if POSTS.exists():
        seen = {r["id"] for r in read_posts()}
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    # Old files keyed searches by list position ("etbu:3"). Current keys end in a 12-character
    # hash, which can be all digits, so only short numbers count as the old format.
    if any(re.fullmatch(r"\w+:\d{1,3}", k) for k in state):
        # Positions shift when handles or aggregators are added. Carry each over to its
        # query text where it still lines up.
        old = build_queries(schools, player_handles(roster))
        state = {qkey(sid, q): state[f"{sid}:{i}"] for i, (sid, q) in enumerate(old) if f"{sid}:{i}" in state}
    # Searches the post cap cut short: key -> {"since": id or "", "until": oldest post read}.
    # The next run reads that gap first, so a busy day's older posts aren't skipped.
    backlog: dict[str, dict] = state.pop("_backlog", {})
    endpoint = "all" if a.archive else "recent"
    budget, read, new = a.max_posts, 0, []

    def search(sid: str, q: str, extra: dict) -> tuple[bool, str | None, str | None]:
        """Read every page of one query while the budget lasts. Saves new posts.
        Returns (finished, newest post ID, oldest post ID) for the posts read."""
        nonlocal budget, read
        params = {
            "query": q,
            "tweet.fields": "created_at,author_id,public_metrics,lang,note_tweet",  # note_tweet = full text of long posts
            "expansions": "author_id",
            "user.fields": "username,name,description",
            **extra,
        }
        newest = oldest = None
        while budget > 0:
            params["max_results"] = max(10, min(100, budget))
            res = call(endpoint, params, tok)
            posts = res.get("data", [])
            users = {u["id"]: u for u in res.get("includes", {}).get("users", [])}
            read += len(posts); budget -= len(posts)
            for p in posts:
                if newest is None or int(p["id"]) > int(newest):
                    newest = p["id"]
                if oldest is None or int(p["id"]) < int(oldest):
                    oldest = p["id"]
                if p["id"] in seen:
                    continue
                seen.add(p["id"])
                u = users.get(p["author_id"], {})
                full = p.get("note_tweet", {}).get("text") or p.get("text", "")  # untruncated text
                new.append({
                    "id": p["id"], "school_id": sid, "created_at": p.get("created_at"),
                    "username": u.get("username"), "author_name": u.get("name"),
                    "text": redact(full), "url": f'https://x.com/{u.get("username", "i")}/status/{p["id"]}',
                    "players": match_players(full, u, sid, roster, handles),
                    "found_via": endpoint,
                })
            token_next = res.get("meta", {}).get("next_token")
            if not token_next or not posts:
                return True, newest, oldest
            params["next_token"] = token_next
            time.sleep(1.1)  # full-archive allows about one request per second
        return False, newest, oldest

    for qi, (sid, q) in enumerate(queries):
        key = qkey(sid, q)
        if budget <= 0:
            print("Post cap reached; stopping. Searches not reached run from where they left off next time.")
            break
        before = read
        if a.archive:
            extra = {}
            if a.start: extra["start_time"] = f"{a.start}T00:00:00Z"
            if a.end: extra["end_time"] = f"{a.end}T00:00:00Z"
            search(sid, q, extra)
            print(f"[{sid} q{qi}] {read - before} posts")
            time.sleep(1.1)
            continue

        gap = backlog.get(key)
        if gap and post_age_days(gap["until"]) > 6.9:
            print(f"[{sid} q{qi}] backlog is older than recent search's 7 days; dropping it "
                  f"(use --archive to recover it)")
            backlog.pop(key)
            gap = None
        if gap:
            extra = {"until_id": gap["until"]}
            if gap.get("since") and post_age_days(gap["since"]) < 6.5:
                extra["since_id"] = gap["since"]
            done, _, oldest = search(sid, q, extra)
            if not done:
                if oldest:
                    gap["until"] = oldest
                print(f"[{sid} q{qi}] {read - before} posts (backlog continues next run)")
                continue
            backlog.pop(key)
            time.sleep(1.1)

        extra = {}
        last = state.get(key)
        if last and post_age_days(last) < 6.5:
            # Recent search rejects a since_id older than 7 days. A query that has been quiet
            # that long just searches the whole 7-day window again (seen posts are skipped).
            extra["since_id"] = last
        done, newest, oldest = search(sid, q, extra)
        if newest and (not last or int(newest) > int(last)):
            state[key] = newest
        if not done and oldest:
            backlog[key] = {"since": extra.get("since_id", ""), "until": oldest}
        print(f"[{sid} q{qi}] {read - before} posts" + ("" if done else " (cap hit; the rest is read next run)"))
        time.sleep(1.1)
    if backlog:
        state["_backlog"] = backlog

    with POSTS.open("a", encoding="utf-8") as f:
        for r in new:
            f.write(post_line(r))
    if not a.archive:
        STATE.write_text(json.dumps(state, indent=2))

    print(f"\n{read} posts read (~${read * EST_COST_PER_POST:.2f} at ${EST_COST_PER_POST}/post), {len(new)} new saved to {POSTS.relative_to(ROOT)}")
    for r in new:
        tag = f'  -> {", ".join(r["players"])}' if r["players"] else ""
        print(f'\n[{r["school_id"]}] {r["created_at"][:10]} @{r["username"]}{tag}\n  {r["text"][:220].replace(chr(10), " ")}\n  {r["url"]}')
    return 0


if __name__ == "__main__":
    sys.exit(main())
