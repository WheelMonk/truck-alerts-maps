"""Reads citations per police department from Illinois's Traffic Stop Study into a small table the Ticket areas build uses.

    python3 scripts/read_illinois_report.py 2023 part-2-a.pdf part-2-b.pdf ...

The state's site (ilga.gov) refuses automated downloads, so someone downloads the PDFs of "Part II Detailed Tables" in a
browser first. Needs pdftotext (poppler-utils). Writes scripts/illinois-citations-<year>.csv.
"""

import csv
import os
import re
import subprocess
import sys

NUMBER = re.compile(r"(?<![\[\d.,])(\d[\d,]*) +\([\d.]+%\)")  # "1,030,005 (46%)", not the ranges in brackets
OUTCOMES = ("Verbal Warning", "Written Warning", "Citation")
STATE = "ILLINOIS STATEWIDE RESULTS"


def count(line):
    return sum(int(n.replace(",", "")) for n in NUMBER.findall(line))


def departments(text, year):
    """{name: (stops, citations)}. Citations are None for departments with too few stops to break down."""
    out = {}
    for page in text.split("\f"):
        name = re.search(rf"Summary of Traffic Stops for {year} - (.*?)(?: {{2,}}|\n)", page)
        stops = re.search(r"Total stops: ([\d,]+)", page)
        if not name or not stops:
            continue
        stops, citations = int(stops[1].replace(",", "")), None
        panel = re.search(r"Panel: 3 .*?\n(.*?)Citation Ratio", page, re.S)
        if panel:
            # An outcome that never happened has no row, so rows and labels pair up in order.
            lines = panel[1].split("\n")
            rows = [count(li) for li in lines if NUMBER.search(li)]
            labels = [o for li in lines for o in OUTCOMES if li.strip().startswith(o)]
            if len(rows) != len(labels) or sum(rows) != stops:
                raise ValueError(f"{name[1]}: outcomes {labels} {rows} don't add up to {stops} stops")
            citations = dict(zip(labels, rows)).get("Citation", 0)
        out[name[1].split(" - INCOMPLETE")[0]] = (stops, citations)
    return out


def main():
    year, pdfs = int(sys.argv[1]), sys.argv[2:]
    found = {}
    for pdf in pdfs:
        found.update(departments(subprocess.run(["pdftotext", "-layout", pdf, "-"], check=True, capture_output=True, text=True).stdout, year))
    state_stops, state_citations = found.pop(STATE)
    rows = {n: v for n, v in found.items() if " DISTRICT - " not in n}  # Chicago's districts are in its total
    stops, citations = sum(s for s, _ in rows.values()), sum(c or 0 for _, c in rows.values())
    print(f"{len(rows)} departments, {stops:,} of {state_stops:,} stops, {citations:,} of {state_citations:,} citations")
    if not 0.99 <= stops / state_stops <= 1 or not 0.99 <= citations / state_citations <= 1:
        sys.exit("That's not the state's total: are all the PDFs there?")
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), f"illinois-citations-{year}.csv"), "w", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["department", "stops", "citations"])
        w.writerows([n, s, "" if c is None else c] for n, (s, c) in sorted(rows.items()))


if __name__ == "__main__":
    main()
