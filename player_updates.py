"""Offers and commitments that players announce on X.

teammate_scan.py already reads every known player's new posts each day; it passes each
player's own posts to classify(), and anything found is saved to data/player_updates.jsonl.
build_tracker.py shows offers under each player and marks commitments as Committed.

  py player_updates.py "Blessed to receive an offer from Texas A&M-Commerce!"   # test one post
"""
from __future__ import annotations

import json
import re
import sys

from x_search import DATA, post_line

UPDATES = DATA / "player_updates.jsonl"

COMMIT = re.compile(
    r"\b100\s*%\s*committed\b|#committed\b|\bcommitted to\b|\bmy commitment to\b"
    r"|\b(?:i(?:'|’)?m|i am|i have|i've|have|officially|proud(?:ly)?|excited to announce i(?:'|’)?m)"
    r"\s+(?:officially\s+|now\s+)?committ(?:ed|ing)\b", re.I)
NOT_COMMIT = re.compile(
    r"uncommitted|decommit|not committed|committed to (?:the process|getting better|my craft|my team|"
    r"excellence|god|the grind|winning|being|my family|this game|greatness|hard work)", re.I)
OFFER = re.compile(
    r"\b(?:receiv(?:e|ed|ing)|earn(?:ed)?|been offered|extended|got|blessed (?:to|with)|grateful for)\b"
    r".{0,50}\boffer\b|\boffer from\b|\bblessed to be offered\b", re.I)
NOT_OFFER = re.compile(r"open to (?:all )?offers|looking for (?:an? )?offers?|no offers", re.I)
WALK_ON = re.compile(r"walk[- ]?on|\bPWO\b", re.I)

# The school, written after "offer from", "committed to", etc. Stops at punctuation, a line
# break, a hashtag, a mention, an emoji or a link.
_END = r"(?=[!.,;:?\n#@|(]|\s+(?:and|to play|for|after|i |🙏)|\s*https?://|\s*[\U0001F300-\U0001FAFF☀-➿]|$)"
SCHOOL_AFTER = re.compile(
    r"(?i:offer (?:from|by)|committed to|commitment to|commit(?:ting)? to|offered by)\s+(?i:the\s+)?"
    r"(?P<school>[A-Z0-9][\w&'’.\- ]{1,48}?)" + _END)
MENTION = re.compile(r"@(\w{1,15})")
COACHY = re.compile(r"^coach|coach$|^c_|^cb_", re.I)


def school_named(text: str) -> str:
    """Best guess at the school a post names: text after 'offer from'/'committed to', else the
    first tagged account that doesn't look like a coach's."""
    m = SCHOOL_AFTER.search(text)
    if m:
        return tidy_school(m.group("school"))
    for h in MENTION.findall(text):
        if not COACHY.search(h):
            return "@" + h
    return ""


SMALL_WORDS = {"of", "at", "the", "and", "in"}
UPPER_WORDS = {"a&m", "ut", "utsa", "utep", "smu", "tcu", "byu", "ucla", "usc", "lsu", "unlv",
               "nmsu", "umhb", "etbu", "hpu", "ul", "ccu"}
FILLER = re.compile(r"^(?:the|an?)\s+|\s+(?:football|fb)$|\s+(?:program|team)$", re.I)


def tidy_school(name: str) -> str:
    """'Sul Ross state university' -> 'Sul Ross State University'. Leaves @handles alone; only
    fixes the case of words typed in lowercase or ALL CAPS, so 'McMurry' stays as written."""
    name = FILLER.sub("", (name or "").strip(" -")).strip()
    if not name or name.startswith("@"):
        return name
    words = []
    for i, w in enumerate(name.split()):
        if i and w.lower() in SMALL_WORDS:
            words.append(w.lower())
            continue
        parts = []
        for part in w.split("-"):
            if part.lower() in UPPER_WORDS:
                parts.append(part.upper())
            elif part.islower() or (part.isupper() and len(part) > 4):
                parts.append(part[:1].upper() + part[1:].lower())
            else:
                parts.append(part)
        words.append("-".join(parts))
    return " ".join(words)


def classify(text: str) -> tuple[str, str] | None:
    """('commit' | 'offer' | 'walk-on offer', school) for an offer or commitment post, else None."""
    if COMMIT.search(text) and not NOT_COMMIT.search(text):
        return "commit", school_named(text)
    if OFFER.search(text) and not NOT_OFFER.search(text):
        return ("walk-on offer" if WALK_ON.search(text) else "offer"), school_named(text)
    return None


def read_updates() -> list[dict]:
    """Saved updates. Splits on real newlines only (see x_search.read_posts)."""
    if not UPDATES.exists():
        return []
    return [json.loads(l) for l in UPDATES.read_text(encoding="utf-8").split("\n") if l.strip()]


def save(updates: list[dict]) -> None:
    with UPDATES.open("a", encoding="utf-8") as f:
        for u in updates:
            f.write(post_line(u))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    for t in sys.argv[1:]:
        print(classify(t), "|", t)
