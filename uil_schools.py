#!/usr/bin/env python3
"""Every Texas public high school's UIL football class and division -> data/uil_football.csv.

Run by hand when the UIL posts a new alignment (every two years; the current one covers the 2026
and 2027 seasons) or revises it. Needs pdfplumber (py -m pip install pdfplumber); the daily scans don't.

  py uil_schools.py

Conference 6A has no division here: the UIL splits 6A teams into D1 and D2 only for the playoffs.
"""
from __future__ import annotations

import csv
import re
import sys
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "data" / "uil_football.csv"
BASE = "https://www.uiltexas.org/files/alignments/"
# From https://www.uiltexas.org/alignments/category/align-football
FILES = {
    ("6A", ""): "6abb.pdf",
    ("5A", "D1"): "5ad1fb.pdf", ("5A", "D2"): "5ad2fb.pdf",
    ("4A", "D1"): "4ad1fb.pdf", ("4A", "D2"): "4AD2FB_Rvsd2-27.pdf",
    ("3A", "D1"): "3AD1FB_Rvsd11-4.pdf", ("3A", "D2"): "3AD2FB_Rvsd3-31.pdf",
    ("2A", "D1"): "2ad1fb.pdf", ("2A", "D2"): "FB2AD2_Rvsd10-19.pdf",
    ("1A", "D1"): "1ad1fb.pdf", ("1A", "D2"): "1AD2FB_Rvsd6-15.pdf",
}


def words(pdf: Path) -> list[tuple[float, float, float, str]]:
    """(x start, x end, y, word) for each word on the first page."""
    import pdfplumber
    with pdfplumber.open(pdf) as doc:
        return [(w["x0"], w["x1"], w["top"], w["text"]) for w in
                doc.pages[0].extract_words(x_tolerance=5, use_text_flow=True)]


def parse(pdf: Path) -> list[tuple[int, str]]:
    """(district number, school) from one alignment sheet."""
    ws = sorted(words(pdf), key=lambda w: (w[2], w[0]))
    heads = []  # (x, y, number) of each "District N"
    for i, w in enumerate(ws):
        if w[3] == "District":
            n = next((v for v in ws if abs(v[2] - w[2]) < 2 and 0 < v[0] - w[1] < 8 and v[3].isdigit()), None)
            if n:
                heads.append((w[0], w[2], int(n[3])))
    cols: list[float] = []
    for x, _, _ in sorted(heads):
        if not cols or x - cols[-1] > 20:
            cols.append(x)
    top = min(y for _, y, _ in heads)
    out = []
    for ci, cx in enumerate(cols):
        right = cols[ci + 1] if ci + 1 < len(cols) else 1e9
        mine = [w for w in ws if cx - 4 <= w[0] < right - 4 and w[2] >= top - 2]
        lines: list[list] = []
        for w in sorted(mine, key=lambda w: (w[2], w[0])):
            if lines and abs(lines[-1][0][2] - w[2]) < 2.5:
                lines[-1].append(w)
            else:
                lines.append([w])
        district, name = 0, ""
        for ln in lines:
            ln.sort()
            text = " ".join(w[3] for w in ln).strip()
            m = re.fullmatch(r"District (\d+)", text)
            if m:
                if name:
                    out.append((district, name))
                district, name = int(m.group(1)), ""
            elif ln[0][0] - cx > 1.5 and name:
                name += " " + text  # an indented line continues the name above
            else:
                if name:
                    out.append((district, name))
                name = text
        if name:
            out.append((district, name))
    return [(d, re.sub(r"\s+", " ", n)) for d, n in out]


def main() -> int:
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        for (conf, div), f in FILES.items():
            pdf = Path(tmp) / f
            req = urllib.request.Request(BASE + f, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=60) as r:
                pdf.write_bytes(r.read())
            got = [(d, n) for d, n in parse(pdf) if d and not re.search(r"\*\s*$", n)]
            print(f"{conf} {div or '  '}: {len(got)} schools in {len({d for d, _ in got})} districts")
            rows += [{"school": re.sub(r"\s*\+\s*$", "", n), "class": conf, "division": div, "district": d} for d, n in got]
    with OUT.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, ["school", "class", "division", "district"])
        w.writeheader()
        w.writerows(sorted(rows, key=lambda r: (r["class"], r["division"], r["district"], r["school"])))
    print(f"Wrote {OUT.relative_to(ROOT)} ({len(rows)} schools)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
