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
    r"\b\d{3,4}\s*%\s*committed\b|#committed\b|\bcommitted to\b|\bmy commitment to\b"
    r"|\b(?:i(?:'|’)?m|i am|i have|i've|have|officially|proud(?:ly)?|excited to announce i(?:'|’)?m)"
    r"\s+(?:officially\s+|now\s+)?committ(?:ed|ing)\b", re.I)
_ALONE = r"(?=[^\w@#\n]*(?:$|\n|@|#|https?:))"  # nothing after it on the line but a tag or a link
# "COMMITTED!!! @SulRossFB", "I have decided to commit to..."
COMMIT_ALSO = re.compile(
    rf"^\W*(?:officially\s+)?committed\b{_ALONE}"
    r"|\b(?:decided|decision|choos(?:e|ing)|chosen|chose|going|proud|happy|excited|blessed|honou?red)"
    r"\s+to\s+(?:officially\s+)?commit\b(?!\s+to\s+(?:my|the|this|being|getting)\b)"
    r"|\b(?:will be|i(?:'|\u2019)?m|i am)\s+(?:officially\s+)?committing\b(?!\s+to\s+(?:my|the|this|being|getting)\b)",
    re.I | re.M)
# No "commit" in it, so nothing in the post may say the player is still looking.
NEW_SCHOOL = re.compile(
    r"^\W*(?:officially\s+)?signed\b(?=[^\w@\n]*@)|^\W*(?:my\s+)?new home\b(?=[^\w@\n]*@)"
    r"|\bsigned\s+(?:my\s+)?(?:nli|national letter|letter of intent)\b|\bsigned to (?:play|continue)\b"
    r"|\b(?:will be|i(?:'|\u2019)?m|i am|officially)\s+(?:officially\s+)?transferring to\s+(?!(?:an?|another|any|some\w*|the next|play)\b)"
    r"|\b(?:will be|i(?:'|\u2019)?ll be|i will|i am|i(?:'|\u2019)?m)\s+(?:officially\s+)?continu(?:e|ing) my\b[^.!?\n]{0,60}?"
    r"\b(?:career|journey)\s+at\s+(?!(?:an?|another|any|some\w*|the next)\b)", re.I | re.M)
STILL_LOOKING = re.compile(
    r"\boffer|\blooking for\b|\bopportunity to\b|\benter(?:ed|ing)?\b.{0,30}\bportal\b|\bin the\b.{0,20}\bportal\b|"
    r"\bagen(?:t|cy)\b|\brepresent|\bNIL\b|\bmanagement\b|\bsports group\b", re.I)
SOMEONE_ELSE = re.compile(r"\bcongrat|\bproud of\b|\bshout ?out\b", re.I)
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
_OFFERED = r"offer (?:(?:as an?\s+)?\(?PWO\)? (?:for|from|to|at)|to play (?:football )?(?:at|for)|from|by|to)"
_AT = r"continu(?:e|ing) my\b[^.!?\n]{0,60}?\b(?:career|journey) at"
SCHOOL_AFTER = re.compile(
    rf"(?i:{_OFFERED}|committed to|commitment to|commit(?:ting)? to|transferring to|offered by|{_AT})\s+(?i:the\s+)?"
    r"(?P<school>[A-Z0-9][\w&'’.\- ]{1,48}?)" + _END)
MENTION = re.compile(r"@(\w{1,15})")
# "offer from @GracelandFB": the account right after the phrase is the school's.
MENTION_AFTER = re.compile(rf"(?i:{_OFFERED}|committed to|commit(?:ting)? to|transferring to|offered by|{_AT})\s+@(\w{{1,15}})")
# The same in lowercase: "an offer from blinn junior college", "to play at the next level from
# Graceland university". Needs a word like "college", so ordinary sentences don't match.
_LW = r"(?!(?:from|at|to|for|the|by|my|an?|next|level|play|with|and|in|this|their)\b)[\w&'’.-]+"
LOWER_AFTER = re.compile(
    rf"(?i)\b(?:offer|committed|commitment)\b[^.!?\n@]{{0,60}}?\b(?:from|at|to|for|by)\s+(?:the\s+)?"
    rf"(?P<school>university of(?: {_LW}){{1,4}}|(?:{_LW}\s+){{1,4}}(?:university|college|state)\b)")
COACHY = re.compile(r"coach|^c_|^cb_", re.I)


def school_named(text: str) -> str:
    """Best guess at the school a post names: text after 'offer from'/'committed to', else the
    account tagged there, else the first tagged account that doesn't look like a coach's."""
    text = re.sub(r"\bUniv?\.? of\b", "University of", text.replace("\xa0", " "))
    text = re.sub(r"\b(St|Mt|Univ?)\.(?= [A-Z])", r"\1", text)  # this full stop doesn't end the name
    m = SCHOOL_AFTER.search(text)
    if m:
        return tidy_school(m.group("school"))
    m = MENTION_AFTER.search(text)
    if m:
        return "@" + m.group(1)
    m = LOWER_AFTER.search(text)
    if m:
        return tidy_school(m.group("school"))
    for h in MENTION.findall(text):
        if not COACHY.search(h):
            return "@" + h
    return ""


SMALL_WORDS = {"of", "at", "the", "and", "in"}
UPPER_WORDS = {"a&m", "ut", "utsa", "utep", "smu", "tcu", "byu", "ucla", "usc", "lsu", "unlv",
               "nmsu", "umhb", "etbu", "hpu", "ul", "ccu"}
FILLER = re.compile(r"^(?:the|an?|division \d|d[123])\s+|\s+(?:football|fb|athletics)$|\s+(?:program|team)$", re.I)


def tidy_school(name: str) -> str:
    """'Sul Ross state university' -> 'Sul Ross State University'. Leaves @handles alone; only
    fixes the case of words typed in lowercase or ALL CAPS, so 'McMurry' stays as written."""
    name = FILLER.sub("", (name or "").strip(" -")).strip()
    if not name or name.startswith("@"):
        return name
    shouting = name.isupper()  # an all-caps graphic: every word gets tidied
    words = []
    for i, w in enumerate(name.split()):
        if i and w.lower() in SMALL_WORDS:
            words.append(w.lower())
            continue
        parts = []
        for part in w.split("-"):
            if part.lower() in UPPER_WORDS:
                parts.append(part.upper())
            elif part.islower() or (part.isupper() and (len(part) > 4 or shouting)):
                parts.append(part[:1].upper() + part[1:].lower())
            else:
                parts.append(part)
        words.append("-".join(parts))
    return " ".join(words)


# A school's name on an offer graphic: "Sul Ross State University", "University of Texas at
# Tyler", "Texas A&M-Commerce". Words must start with a capital (graphics are usually all caps),
# which keeps OCR noise and ordinary sentences out.
_W = r"[A-Z][A-Za-z&'’.\-]*"
_KEY = r"(?i:State University|University|College|State|Tech|A&M(?:-[a-z]+)?|Institute|Academy|Football|Athletics)"
IMAGE_SCHOOL = re.compile(
    rf"\b(?i:University|College) (?i:of)(?: (?i:the|at))?(?: {_W}){{1,4}}"
    rf"|\b(?:{_W} ){{0,4}}{_W}[ -]{_KEY}\b(?: (?i:University))?")
# Words on a graphic that come before the school's name, never part of it.
LEAD_NOISE = {"congratulations", "congrats", "blessed", "to", "receive", "received", "an", "a", "offer",
              "from", "by", "the", "after", "great", "conversation", "with", "coach", "i", "am", "have",
              "my", "first", "official", "agtg", "proud", "excited", "announce", "committed", "commit",
              "transfer", "portal", "and", "on", "of", "receiving", "earned", "for", "pwo", "walk-on"}
NOT_SCHOOL = re.compile(r"\b(?:high school|hs|isd)\b", re.I)


def school_in_image(img_text: str, own_school: list[str], player: str = "") -> str:
    """The school an offer graphic names, read from OCR text (one line per text line).
    'offer from X' wins; else the first line naming a college that isn't the player's own."""
    flat = " ".join(img_text.split())
    m = SCHOOL_AFTER.search(flat)
    if m and not any(a.lower() in m.group("school").lower() for a in own_school if len(a) > 3):
        return tidy_school(m.group("school"))
    own = [a.lower() for a in own_school if len(a) > 3 and not a.startswith("@")]
    skip = LEAD_NOISE | {w.lower() for w in player.split()}
    for line in img_text.splitlines():
        for m in IMAGE_SCHOOL.finditer(line):
            words = m.group(0).strip(" -").split()
            while len(words) > 1 and words[0].lower().strip(".,!") in skip:
                words.pop(0)
            name = " ".join(words)
            low = name.lower()
            if len(words) < 2 and "-" not in name or NOT_SCHOOL.search(name) \
                    or any(a in low or low in a for a in own):
                continue
            return tidy_school(name)
    return ""


def classify(text: str) -> tuple[str, str] | None:
    """('commit' | 'offer' | 'walk-on offer', school) for an offer or commitment post, else None."""
    if COMMIT.search(text) and not NOT_COMMIT.search(text):
        return "commit", school_named(text)
    if not SOMEONE_ELSE.search(text) and not NOT_COMMIT.search(text) and (
            COMMIT_ALSO.search(text) or (NEW_SCHOOL.search(text) and not STILL_LOOKING.search(text))):
        return "commit", school_named(text)
    if OFFER.search(text) and not NOT_OFFER.search(text):
        return ("walk-on offer" if WALK_ON.search(text) else "offer"), school_named(text)
    return None


def read_updates() -> list[dict]:
    """Saved updates. Splits on real newlines only (see x_search.read_posts)."""
    if not UPDATES.exists():
        return []
    return [json.loads(l) for l in UPDATES.read_text(encoding="utf-8").split("\n") if l.strip()]


def rewrite(updates: list[dict]) -> None:
    """Replace the whole file (used when older updates get their school filled in)."""
    UPDATES.write_text("".join(post_line(u) for u in updates), encoding="utf-8")


def save(updates: list[dict]) -> None:
    with UPDATES.open("a", encoding="utf-8") as f:
        for u in updates:
            f.write(post_line(u))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    for t in sys.argv[1:]:
        print(classify(t), "|", t)
