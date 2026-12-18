"""Season stats and games played for every ASC football player, from each school's own
stats page (free; no X API). Writes data/player_stats.json, which build_tracker.py uses for
the Stats and Games columns and the "played this season" filter.

  py player_stats.py                 # current season, all schools
  py player_stats.py --season 2026 --school hsu

Sidearm sites (HSU, UMHB, HPU, ETBU, McMurry) have a cumulative stats page at
/sports/football/stats/<season> with captioned tables, including "Player Participation"
(games played for everyone who appeared). Presto (Schreiner) has the same stats on its team
page, without captions: the overall tables come first, then conference-only copies.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
OUT = DATA / "player_stats.json"
UA = "Mozilla/5.0 (compatible; asc-portal-monitor/0.1)"
SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "v"}


def name_key(name: str) -> str:
    """'Mays, J.D.' / 'J.D. Mays' / 'JD Mays' -> 'jd mays'. 'Last, First' is flipped; suffixes go."""
    name = name.strip()
    if "," in name:
        last, first = name.split(",", 1)
        if first.strip().lower().strip(". ") not in SUFFIXES:
            name = f"{first} {last}"
    words = [re.sub(r"[^a-z0-9]", "", w) for w in name.lower().replace("-", " ").split()]
    return " ".join(w for w in words if w and w not in SUFFIXES)


class Tables(HTMLParser):
    """Every <table> on a page: caption plus rows of cell text."""

    def __init__(self) -> None:
        super().__init__()
        self.tables: list[dict] = []
        self.stack: list[dict] = []
        self.cell: str | None = None
        self.cap: str | None = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.stack.append({"caption": "", "rows": []})
        elif not self.stack:
            return
        elif tag == "caption":
            self.cap = ""
        elif tag == "tr":
            self.stack[-1]["rows"].append([])
        elif tag in ("td", "th"):
            self.cell = ""

    def handle_endtag(self, tag):
        if not self.stack:
            return
        if tag == "table":
            self.tables.append(self.stack.pop())
        elif tag == "caption" and self.cap is not None:
            self.stack[-1]["caption"] = " ".join(self.cap.split())
            self.cap = None
        elif tag in ("td", "th") and self.cell is not None:
            if self.stack[-1]["rows"]:
                self.stack[-1]["rows"][-1].append(" ".join(self.cell.split()))
            self.cell = None

    def handle_data(self, data):
        if self.cap is not None:
            self.cap += data
        if self.cell is not None:
            self.cell += data


def fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode("utf-8", errors="replace")


def tables(page: str) -> list[dict]:
    p = Tables()
    p.feed(page)
    return p.tables


def num(s: str) -> float | int | str:
    s = (s or "").strip().rstrip("%")
    if s in ("", "-"):
        return 0
    try:
        f = float(s)
        return int(f) if f.is_integer() else f
    except ValueError:
        return s


def first_part(s: str) -> float | int | str:
    """'14.0-48' (TFL-yards) -> 14."""
    return num((s or "").split("-")[0])


# ---- Sidearm ----------------------------------------------------------------------------

# caption -> (category, {our field: column header})
SIDEARM = {
    "Individual Passing Statistics": ("pass", {"gp": "GP", "cmp": "COMP", "att": "ATT", "yds": "YDS", "td": "TD", "int": "INT"}),
    "Individual Rushing Statistics": ("rush", {"gp": "GP", "att": "ATT", "yds": "Net", "td": "TD", "long": "Long"}),
    "Individual Receiving Statistics": ("rec", {"gp": "GP", "no": "NO", "yds": "YDS", "td": "TD", "long": "Long"}),
    "Individual Defensive Statistics": ("def", {"gp": "GP", "tot": "TOT", "tfl": "TFL-YDS", "sacks": "Sacks-YDS",
                                                 "int": "INT", "pbu": "BU", "ff": "FF"}),
    "Individual Field Goals Statistics": ("fg", {"made_att": "FGM-FGA", "long": "Long", "blk": "BLK", "u20": "I20",
                                                  "d20": "20-29", "d30": "30-39", "d40": "40-49", "d50": "50+"}),
    "Individual Punting Statistics": ("punt", {"no": "NO", "yds": "YDS", "avg": "AVG", "long": "Long", "tb": "TB",
                                               "fc": "FC", "i20": "I20", "p50": "50+", "blk": "BLK"}),
    "Individual Kickoffs Statistics": ("ko", {"no": "NO", "yds": "YDS", "avg": "AVG", "tb": "TB", "ob": "OB"}),
    "Individual Kickoff Return Statistics": ("kr", {"no": "NO", "yds": "YDS", "td": "TD"}),
    "Individual Punt Return Statistics": ("pr", {"no": "NO", "yds": "YDS", "td": "TD"}),
}
ATT_PAIRS = {"made_att", "u20", "d20", "d30", "d40", "d50"}  # "8-9" made-attempted, kept as text
NOT_A_PLAYER = re.compile(r"^(total|totals|team|opponents?|tm)$", re.I)


def sidearm_name(cell: str, number: str) -> str:
    """'Jones, Cayden 30 Jones, Cayden' (name, jersey, name again for small screens) -> 'Jones, Cayden'."""
    if number and f" {number} " in cell:
        return cell.split(f" {number} ")[0]
    half = cell[: len(cell) // 2].strip()
    return half if cell.endswith(half) and half else cell


def parse_sidearm(page: str) -> dict[str, dict]:
    players: dict[str, dict] = {}
    for t in tables(page):
        cap = t["caption"]
        rows = [r for r in t["rows"] if r]
        if not rows:
            continue
        head = rows[0]
        if cap == "Player Participation":
            for r in rows[1:]:
                if len(r) >= 3 and r[1] and not NOT_A_PLAYER.match(r[1]):
                    p = players.setdefault(name_key(r[1]), {"name": r[1], "number": r[0]})
                    p["gp"] = max(p.get("gp", 0), num(r[2]) or 0)
            continue
        if cap == "Individual Scoring Statistics":
            for r in rows:
                # Data rows: #, Player, TD, FG, SAF, then PAT made-attempted by kick, rush, ... ; PTS last.
                if len(r) >= 6 and r[1] and not NOT_A_PLAYER.match(r[1]) and re.fullmatch(r"\d+-\d+", r[5]) \
                        and r[5] != "0-0":
                    name = sidearm_name(r[1], r[0])
                    players.setdefault(name_key(name), {"name": name, "number": r[0]})["xp"] = {"made_att": r[5]}
            continue
        if cap not in SIDEARM:
            continue
        cat, cols = SIDEARM[cap]
        idx = {k: head.index(h) for k, h in cols.items() if h in head}
        if "Player" not in head:
            continue
        ni = head.index("Player")
        for r in rows[1:]:
            if len(r) <= ni or not r[ni] or NOT_A_PLAYER.match(r[ni]) or r[0].lower().startswith("total"):
                continue
            name = sidearm_name(r[ni], r[0])
            if NOT_A_PLAYER.match(name):  # "Team Team"
                continue
            p = players.setdefault(name_key(name), {"name": name, "number": r[0]})
            vals = {}
            for k, i in idx.items():
                if i < len(r):
                    vals[k] = r[i] if k in ATT_PAIRS else first_part(r[i]) if k in ("tfl", "sacks") else num(r[i])
            gp = vals.pop("gp", 0)
            if gp:
                p["gp"] = max(p.get("gp", 0), gp)
            p[cat] = vals
    for p in players.values():  # "Mays, J.D." -> "J.D. Mays"
        if "," in p["name"]:
            last, first = p["name"].split(",", 1)
            p["name"] = f"{first.strip()} {last.strip()}"
    return players


# ---- Presto -----------------------------------------------------------------------------

# Header signature (columns after No./Name/Yr/Pos) -> (category, {field: column index after Pos})
def presto_kind(head: list[str]) -> tuple[str, dict[str, int]] | None:
    h = [x.lower() for x in head]
    if h[:4] != ["no.", "name", "yr", "pos"]:
        return None
    rest = h[4:]

    def at(col: str, nth: int = 0) -> int:
        hits = [i for i, x in enumerate(rest) if x == col]
        return 4 + hits[nth] if len(hits) > nth else -1

    if "comp" in rest and "att" in rest:
        return "pass", {"gp": at("gp"), "cmp": at("comp"), "att": at("att"), "yds": at("yds"), "td": at("td"), "int": at("int")}
    if rest[:2] == ["gp", "rush"] and "avg" in rest:
        return "rush", {"gp": at("gp"), "att": at("rush"), "yds": at("yds"), "td": at("td"), "long": at("lg")}
    if "rec/g" in rest:
        return "rec", {"gp": at("gp"), "no": at("rec"), "yds": at("yds"), "td": at("td"), "long": at("lg")}
    if "fgm" in rest and "fga" in rest:
        return "fg", {"gp": at("gp"), "fgm": at("fgm"), "fga": at("fga"), "long": at("lg"),
                      "xpm": at("xpm"), "xpa": at("xpa")}
    if "punt" in rest and "in20" in rest:
        return "punt", {"gp": at("gp"), "no": at("punt"), "yds": at("yds"), "avg": at("avg"), "long": at("lg"),
                        "i20": at("in20"), "fc": at("fc"), "tb": at("tb"), "blk": at("blk")}
    if rest[:1] == ["kr"] and "pr" in rest:
        return "ret", {"kr_no": at("kr"), "kr_yds": at("yds"), "kr_td": at("td"),
                       "pr_no": at("pr"), "pr_yds": at("yds", 1), "pr_td": at("td", 1)}
    if "tkl" in rest and "tot" in rest:
        return "def", {"gp": at("gp"), "tot": at("tot"), "sacks": at("sck"), "tfl": at("tfl"),
                       "ff": at("ff"), "int": at("int"), "pbu": at("brup")}
    if rest[:1] == ["gp"]:
        return "gp", {"gp": at("gp")}  # all-purpose yards etc.: only games played
    return None


def parse_presto(page: str) -> dict[str, dict]:
    players: dict[str, dict] = {}
    seen: set[str] = set()
    for t in tables(page):
        rows = [r for r in t["rows"] if r]
        kind = presto_kind(rows[0]) if rows else None
        if not kind:
            continue
        cat, idx = kind
        if cat in seen and cat != "gp":
            continue  # the conference-only copy of a table already read
        seen.add(cat)
        for r in rows[1:]:
            if len(r) < 5 or not r[1] or NOT_A_PLAYER.match(r[1]) or r[0].lower().startswith("total"):
                continue
            p = players.setdefault(name_key(r[1]), {"name": r[1], "number": r[0]})
            vals = {k: num(r[i]) for k, i in idx.items() if 0 <= i < len(r)}
            gp = vals.pop("gp", 0)
            if gp:
                p["gp"] = max(p.get("gp", 0), gp)
            if cat == "fg":
                p["fg"] = {"made_att": f'{vals.get("fgm", 0)}-{vals.get("fga", 0)}', "long": vals.get("long", 0)}
                if vals.get("xpa"):
                    p["xp"] = {"made_att": f'{vals.get("xpm", 0)}-{vals["xpa"]}'}
            elif cat == "ret":
                if vals.get("kr_no"):
                    p["kr"] = {"no": vals["kr_no"], "yds": vals.get("kr_yds", 0), "td": vals.get("kr_td", 0)}
                if vals.get("pr_no"):
                    p["pr"] = {"no": vals["pr_no"], "yds": vals.get("pr_yds", 0), "td": vals.get("pr_td", 0)}
            elif cat != "gp":
                p[cat] = vals
    return players


# ---- Summary for the tracker ------------------------------------------------------------

def one(x) -> str:
    """43.11 -> '43.1'; 38 -> '38'."""
    return f"{x:.1f}".removesuffix(".0") if isinstance(x, (int, float)) else str(x or 0)


def summary(p: dict, position: str = "") -> str:
    """One short line of a player's season, most relevant stats first for his position."""
    if not p:
        return ""
    bits: dict[str, str] = {}
    if (s := p.get("pass")) and s.get("att"):
        bits["pass"] = f'{s.get("cmp", 0)}/{s["att"]} pass, {s.get("yds", 0)} yds, {s.get("td", 0)} TD, {s.get("int", 0)} INT'
    if (s := p.get("rush")) and s.get("att"):
        bits["rush"] = f'{s["att"]} car, {s.get("yds", 0)} yds, {s.get("td", 0)} TD'
    if (s := p.get("rec")) and s.get("no"):
        bits["rec"] = f'{s["no"]} rec, {s.get("yds", 0)} yds, {s.get("td", 0)} TD'
    if (s := p.get("def")) and s.get("tot"):
        d = [f'{s["tot"]:g} tkl']
        d += [f'{s[k]:g} {lbl}' for k, lbl in (("tfl", "TFL"), ("sacks", "sk"), ("int", "INT"), ("pbu", "PBU"), ("ff", "FF"))
              if isinstance(s.get(k), (int, float)) and s.get(k)]
        bits["def"] = ", ".join(d)
    if (s := p.get("fg")) and s.get("made_att") not in (None, "0-0"):
        bits["fg"] = f'FG {s["made_att"]}' + (f', long {s["long"]}' if s.get("long") else "")
    if (s := p.get("xp")) and s.get("made_att"):
        bits["fg"] = (bits["fg"] + ", " if "fg" in bits else "") + f'XP {s["made_att"]}'
    if (s := p.get("ko")) and s.get("no"):
        bits["ko"] = f'{s["no"]} KO, {one(s.get("avg"))} avg' + (f', {s["tb"]} TB' if s.get("tb") else "")
    if (s := p.get("punt")) and s.get("no"):
        bits["punt"] = f'{s["no"]} punt{"" if s["no"] == 1 else "s"}, {one(s.get("avg"))} avg' + (f', {s["i20"]} I20' if s.get("i20") else "")
    ret = []
    for k, lbl in (("kr", "KR"), ("pr", "PR")):
        if (s := p.get(k)) and s.get("no"):
            ret.append(f'{s["no"]} {lbl}, {s.get("yds", 0)} yds' + (f', {s["td"]} TD' if s.get("td") else ""))
    if ret:
        bits["ret"] = "; ".join(ret)
    pos = position.upper()
    if not pos.strip():
        # No position on the roster: lead with whatever he did most of.
        weight = {"pass": (p.get("pass") or {}).get("yds", 0), "rush": (p.get("rush") or {}).get("yds", 0),
                  "rec": (p.get("rec") or {}).get("yds", 0), "def": 10 * ((p.get("def") or {}).get("tot", 0) or 0),
                  "fg": 300 if "fg" in bits else 0, "punt": 200 if "punt" in bits else 0,
                  "ko": 150 if "ko" in bits else 0,
                  "ret": sum((p.get(k) or {}).get("yds", 0) or 0 for k in ("kr", "pr")) / 2}
        keys = sorted(bits, key=lambda k: -(weight.get(k) or 0))
        return " · ".join(bits[k] for k in keys[:2])
    order = (["pass", "rush", "rec"] if re.search(r"QB|QUARTER", pos) else
             ["rush", "rec", "ret"] if re.search(r"RB|RUNNING|HB|FB", pos) else
             ["rec", "rush", "ret"] if re.search(r"WR|TE|RECEIVER|TIGHT", pos) else
             ["punt", "ko", "fg"] if re.search(r"\bP\b|PUNT", pos) and not re.search(r"\bK\b|KICK", pos) else
             ["fg", "ko", "punt"] if re.search(r"\bK\b|KICK", pos) else
             ["def", "ret"])
    keys = [k for k in order if k in bits] + [k for k in bits if k not in order]
    return " · ".join(bits[k] for k in keys[:2])


def load() -> dict:
    """{'season': ..., 'schools': {school_id: {'url': ..., 'players': {name_key: {...}}}}}"""
    return json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {"schools": {}}


def same_person(a: str, b: str) -> bool:
    """Two name keys that can be one player: same last name, and the first names are equal, one
    starts the other ('christian' / 'sirchristian'), or one is two initials and the other starts
    with the first of them ('ej' / 'eric', 'jd' / 'jaden')."""
    pa, pb = a.split(), b.split()
    if not pa or not pb or pa[-1] != pb[-1]:
        return False
    fa, fb = pa[0], pb[0]
    if fa.startswith(fb) or fb.startswith(fa):
        return True
    short, long_ = sorted((fa, fb), key=len)
    return len(short) == 2 and len(long_) > 2 and long_[0] == short[0]


def _zero(group) -> bool:
    return not isinstance(group, dict) or not any(
        v not in (0, "", "0", "0-0", None) for v in group.values())


def merge_lines(lines: list[dict]) -> dict:
    """One season line from a player listed under two names on the stats page ('Eric Stovall' in
    receiving, 'Ej Stovall' in defense): start from the line with the most games, then take each
    stat group the others have that it lacks or has only zeros in."""
    lines = sorted(lines, key=lambda l: -(l.get("gp") or 0))
    out = dict(lines[0])
    for other in lines[1:]:
        for k, v in other.items():
            if isinstance(v, dict) and _zero(out.get(k)) and not _zero(v):
                out[k] = v
        out["number"] = out.get("number") or other.get("number", "")
        out["gp"] = max(out.get("gp") or 0, other.get("gp") or 0)
    return out


def find(stats: dict, school_id: str, name: str) -> dict:
    """A tracker player's season line, by school and name (tolerant of 'J.D.'/'JD', suffixes,
    'Christian'/'SirChristian' and 'EJ'/'Eric'). Stats pages sometimes list one player under two
    names in different tables; when the exact name and exactly one such variant are both there,
    their lines are merged."""
    players = stats.get("schools", {}).get(school_id, {}).get("players", {})
    key = name_key(name)
    exact = players.get(key)
    others = [p for k, p in players.items() if k != key and same_person(key, k)]
    if exact and len(others) == 1:
        return merge_lines([exact, others[0]])
    if exact:
        return exact
    return others[0] if len(others) == 1 else {}


def stats_url(school: dict, season: int) -> str:
    if school.get("stats_url"):
        return school["stats_url"].format(season=season, next=str(season + 1)[2:])
    if school.get("platform") == "sidearm":
        base = school["roster_url"].split("/sports/")[0]
        return f"{base}/sports/football/stats/{season}"
    return ""


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    today = dt.date.today()
    ap.add_argument("--season", type=int, default=today.year if today.month >= 8 else today.year - 1)
    ap.add_argument("--school")
    a = ap.parse_args()
    schools = json.loads((ROOT / "schools.json").read_text(encoding="utf-8"))["schools"]
    out = load()
    if out.get("season") != a.season:
        out = {"season": a.season, "schools": {}}
    for s in schools:
        if a.school and s["id"] != a.school:
            continue
        url = stats_url(s, a.season)
        if not url:
            print(f"[{s['id']}] no stats page known; skipped")
            continue
        try:
            page = fetch(url)
        except Exception as e:  # keep the last good copy for this school
            print(f"[{s['id']}] couldn't read {url}: {e}")
            continue
        players = parse_presto(page) if s.get("platform") == "presto" else parse_sidearm(page)
        if not players:
            print(f"[{s['id']}] no player stats found at {url}; kept the last copy")
            continue
        played = sum(1 for p in players.values() if p.get("gp"))
        out["schools"][s["id"]] = {"url": url, "updated": today.isoformat(), "players": players}
        print(f"[{s['id']}] {len(players)} players with stats, {played} with games played  ({url})")
    out["season"] = a.season
    OUT.write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
