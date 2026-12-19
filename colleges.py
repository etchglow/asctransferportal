"""College names for offers, so each school appears once, spelled one way.

data/colleges.csv lists each college's name, its football accounts on X and other ways players
write it. Rows can be added by hand; look_up() adds a row when a post says "offer from @account"
and the account isn't listed yet.
"""
from __future__ import annotations

import csv
import re

from x_search import DATA, call_api

COLLEGES = DATA / "colleges.csv"
FIELDS = ["college", "x_handles", "other_names"]
_WORDS = r"[A-Z][\w'’.&-]*(?:[ -](?:(?:at|of|the|and|in)[ -])?[A-Z][\w'’.&-]*){0,4}"
PROFILE_NAME = re.compile(rf"University of {_WORDS}|{_WORDS} (?:University|College)\b")
LABEL = re.compile(r"^(?:(?:The|Official|Home|Page|Account|Twitter|X|Head|Coach|Of)\s+)+", re.I)
SPORT = re.compile(r"\s*\b(?:Football|FB|Athletics|Team|Program)\b.*$", re.I)


def key(name: str) -> str:
    """'The Hendrix College Football' -> 'hendrixcollege'"""
    name = re.sub(r"^the\s+|\s+(?:football|athletics)$", "", name.strip(), flags=re.I)
    return re.sub(r"[^a-z0-9]", "", re.sub(r"\bsaint\b", "st", name.lower()))


class Colleges:
    def __init__(self) -> None:
        self.rows: list[dict] = []
        if COLLEGES.exists():
            with COLLEGES.open(encoding="utf-8-sig", newline="") as f:
                self.rows = list(csv.DictReader(f))
        self.index()

    def index(self) -> None:
        self.handles = {h.strip().lower(): r["college"] for r in self.rows
                        for h in r["x_handles"].split(";") if h.strip()}
        self.names = {key(n): r["college"] for r in self.rows
                      for n in [r["college"], *r["other_names"].split(";")] if n.strip()}

    def name(self, school: str) -> str:
        """The listed name for '@account' or any known spelling; anything else is unchanged."""
        if school.startswith("@"):
            return self.handles.get(school[1:].lower(), school)
        return self.names.get(key(school), school)

    def tagged(self, text: str) -> str:
        """The college whose account a post tags, if there's exactly one."""
        found = {self.handles[h.lower()] for h in re.findall(r"@(\w{1,15})", text) if h.lower() in self.handles}
        return found.pop() if len(found) == 1 else ""

    def look_up(self, handle: str) -> str:
        """The college behind an unlisted account, from its X profile (one lookup, then saved)."""
        try:
            got = call_api("users/by", {"usernames": handle, "user.fields": "description"}).get("data", [])
        except SystemExit as e:
            print(f"  profile lookup failed for @{handle}: {str(e)[:120]}")
            return ""
        name = profile_college(got[0]) if got else ""
        if not name:
            return ""
        name = self.name(name)
        row = next((r for r in self.rows if r["college"] == name), None)
        if row:
            row["x_handles"] = ";".join(x for x in (row["x_handles"], handle) if x)
        else:
            self.rows.append({"college": name, "x_handles": handle, "other_names": ""})
        self.index()
        self.save()
        print(f"  @{handle} is {name}")
        return name

    def save(self) -> None:
        with COLLEGES.open("w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, FIELDS, lineterminator="\n")
            w.writeheader()
            w.writerows(sorted(self.rows, key=lambda r: r["college"].lower()))


def profile_college(u: dict) -> str:
    """'Southwestern College' from a team account's name and bio; '' if it isn't a football team's."""
    name, bio = u.get("name", ""), " ".join(u.get("description", "").split())
    if not re.search(r"football|FB\b", f'{name} {bio} {u.get("username", "")}', re.I) \
            or re.search(r"\bcoach\b|coordinator|recruiting", name, re.I) \
            or re.search(r"\bhigh school\b|\bISD\b|\bHS\b", f"{name} {bio}", re.I):
        return ""
    for part in (name, bio):
        for m in PROFILE_NAME.finditer(part):
            found = LABEL.sub("", m.group(0)).strip()
            if found.lower() not in ("university", "college"):
                return SPORT.sub("", found)
    return ""
