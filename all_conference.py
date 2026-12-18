"""ASC football all-conference teams and individual awards, from the conference's yearly
announcement on ascsports.org. Writes data/all_conference.csv; build_tracker.py marks tracker
players who made a team.

  py all_conference.py                 # every year in PAGES
  py all_conference.py --year 2027 --url https://ascsports.org/news/...   # add a new year

The 2023-2025 pages have one table per team ("First Team Offense" heading, then a table of
Pos./Name/Cl./University/Hometown). 2026 has "First Team All-Conference" headings with
Offense/Defense/Special Teams tables of Name/Class/Position/School. A number after a name
("Jordan Carroll 2") means a repeat honoree and "*" a unanimous pick; both are stripped.
"""
from __future__ import annotations

import argparse
import csv
import html
import re
import sys
from pathlib import Path

from player_stats import DATA, fetch, name_key, same_person, tables

OUT = DATA / "all_conference.csv"
# D3football.com All-Region 3 picks from ASC schools. Kept by hand: the site turns away
# scripted requests, so new years are copied in from a browser (see README).
D3_FILE = DATA / "d3_all_region.csv"
# D3football.com All-America picks from ASC schools, kept by hand the same way.
AA_FILE = DATA / "d3_all_america.csv"
FIELDS = ["year", "team", "unit", "position", "name", "class", "school", "url"]
PAGES = {
    2023: "https://ascsports.org/news/2023/11/15/mckinney-kelley-lead-2023-asc-football-awards-and-all-conference-selections.aspx",
    2024: "https://ascsports.org/news/2024/11/21/brown-charles-and-patterson-lead-2024-asc-football-awards-and-all-conference-selections.aspx",
    2025: "https://ascsports.org/news/2025/11/20/stewart-roden-and-williams-lead-2025-asc-football-awards-and-all-conference-selections.aspx",
    2026: "https://ascsports.org/news/2026/11/17/football-all-conference-awards.aspx",
}
TEAM = re.compile(r"(First Team|Second Team|Third Team|Honorable Mention|Sportsman Team)", re.I)
UNIT = re.compile(r"\b(Offense|Defense|Special Teams)\b", re.I)
# Award titles in the article text, e.g. "Co-Defensive Player of the Year : Kaiden Roden, Hardin-Simmons".
AWARD_TITLE = re.compile(
    r"(?:Co-|Tri-)?(?:Offensive Player|Defensive Player|Offensive Lineman|Defensive Lineman|Special Teams Player|"
    r"Freshman|Newcomer|Coach|Player) of the Year", re.I)
# Text after the last award that isn't part of the winner's school.
AWARD_END = re.compile(r"\s+(?:\d+\s+)*(?:Two-time|Three-time|Outstanding|Sportsman|First Team|Second Team).*$")


def clean_name(s: str) -> str:
    return re.sub(r"[\s*]+\d*\s*$", "", re.sub(r"\*", "", s)).strip()


def text_of(fragment: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


def parse(page: str, year: int, url: str) -> list[dict]:
    rows: list[dict] = []
    starts = [m.start() for m in re.finditer(r"<table", page)]
    parsed = tables(page)
    if len(parsed) != len(starts):  # nested tables would break the pairing; none seen so far
        print(f"  {year}: table count mismatch ({len(parsed)} vs {len(starts)}); check the page")
    # Awards in the text before the first table: "Offensive Player of the Year : Name, School".
    if starts:
        intro = text_of(page[:starts[0]])
        marks = list(AWARD_TITLE.finditer(intro))
        for i, m in enumerate(marks):
            seg = intro[m.end(): marks[i + 1].start() if i + 1 < len(marks) else len(intro)]
            seg = AWARD_END.sub("", re.sub(r"^\s*:\s*", "", seg)).strip()
            title = m.group(0)
            if "coach" in title.lower() or "," not in seg or not seg[:1].isupper():
                continue
            name, school = seg.split(",", 1)
            school = re.sub(r"\s+\d+(\s+\d+)*$", "", school).strip()  # "Hardin-Simmons 2" (repeat winner)
            rows.append({"year": year, "team": title[:1].upper() + title[1:], "unit": "", "position": "",
                         "name": clean_name(name), "class": "", "school": school, "url": url})
    team = unit = ""
    for start, t in zip(starts, parsed):
        before = text_of(page[max(0, start - 2500):start])
        heads = list(TEAM.finditer(before))
        if heads:
            team = heads[-1].group(1).title()
            tail = before[heads[-1].end():]
            unit = UNIT.search(tail).group(1).title() if UNIT.search(tail) else ""
        if team == "Sportsman Team" or not t["rows"]:
            continue
        body = [r for r in t["rows"] if r]
        # The header row is the first row naming a "Name" column; a row above it may hold the unit.
        hi = next((i for i, r in enumerate(body) if any(c.lower() == "name" for c in r)), None)
        if hi is None:
            continue
        if hi > 0 and UNIT.search(" ".join(body[0])):
            unit = UNIT.search(" ".join(body[0])).group(1).title()
        head = [c.lower().rstrip(".") for c in body[hi]]

        def col(*names: str) -> int:
            return next((head.index(n) for n in names if n in head), -1)

        ci = {"name": col("name"), "position": col("pos", "position"), "class": col("cl", "class"),
              "school": col("university", "school")}
        for r in body[hi + 1:]:
            if ci["name"] < 0 or len(r) <= ci["name"] or not r[ci["name"]].strip():
                continue
            get = lambda k: r[ci[k]].strip() if 0 <= ci[k] < len(r) else ""  # noqa: E731
            rows.append({"year": year, "team": team, "unit": unit, "position": get("position"),
                         "name": clean_name(get("name")), "class": get("class"), "school": get("school"), "url": url})
    return rows


def load(path: Path = OUT) -> list[dict]:
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def honors_for(rows: list[dict], school: str, name: str) -> list[dict]:
    """A tracker player's all-conference selections: same school and name. A selection at
    another ASC school also counts when only one player has that name (a transfer within the
    conference)."""
    key = name_key(name)
    mine = [r for r in rows if name_key(r["name"]) == key]
    # Same school: also 'EJ Stovall' on one list and 'Eric Stovall' on another.
    same = [r for r in rows if r["school"] == school and same_person(key, name_key(r["name"]))]
    if same:
        return same
    return mine if len({r["school"] for r in mine}) == 1 else []


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--year", type=int)
    ap.add_argument("--url")
    a = ap.parse_args()
    pages = dict(PAGES)
    if a.year and a.url:
        pages[a.year] = a.url
    years = [a.year] if a.year else sorted(pages)
    keep = [r for r in load() if int(r["year"]) not in years]
    new = []
    for y in years:
        try:
            got = parse(fetch(pages[y]), y, pages[y])
        except Exception as e:
            print(f"{y}: couldn't read {pages[y]}: {e}")
            keep += [r for r in load() if int(r["year"]) == y]  # keep the last good copy
            continue
        teams = {}
        for r in got:
            teams[r["team"]] = teams.get(r["team"], 0) + 1
        print(f"{y}: {len(got)} selections  " + ", ".join(f"{k} {v}" for k, v in teams.items()))
        new += got
    rows = sorted(keep + new, key=lambda r: (-int(r["year"]), r["team"], r["unit"], r["name"]))
    with OUT.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)
    return 0


if __name__ == "__main__":
    sys.exit(main())
