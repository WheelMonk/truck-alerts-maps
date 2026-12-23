#!/usr/bin/env python3
"""Weekly average fuel prices per state, for the app's trip fuel cost.

Reads the spreadsheets the US Energy Information Administration (EIA) updates every week with
its Gasoline and Diesel Fuel Update (public domain, no key):
  pswrgvwall.xls   gasoline by grade: US, regions, and 9 states
  psw18vwall.xls   on-highway diesel: US, regions, and California
  EMM_<grade>_PTE_R5XCA_DPGw.xls   gasoline for the West Coast without California, which the first
                   file leaves out (California's prices would make the rest look over 60 cents too high)
Prices are averages at the pump, taxes included.

EIA doesn't survey every state on its own. A state without its own figure gets its region's
average, and the file says which area each price is for. Columns are found by EIA's series ids
(EMM_EPMR_PTE_R1Z_DPG = regular gasoline, retail, Lower Atlantic, $ per gallon), not by position.

Output: fuel-prices.json (format 1), one entry per state plus the US average.
Needs xlrd (the files are old-style .xls).
"""
import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys

BASE = "https://www.eia.gov/petroleum/gasdiesel/xls/"
HISTORY = "https://www.eia.gov/dnav/pet/hist_xls/"
FILES = {
    "gas": [BASE + "pswrgvwall.xls"] + [HISTORY + f"EMM_{g}_PTE_R5XCA_DPGw.xls" for g in ("EPMR", "EPMM", "EPMP")],
    "diesel": [BASE + "psw18vwall.xls"],
}
GRADES = {"EPMR": "regular", "EPMM": "midgrade", "EPMP": "premium", "EPD2D": "diesel"}
SERIES = re.compile(r"^EM[MD]_(EPMR|EPMM|EPMP|EPD2D)_PTE_([A-Z0-9]+)_DPG$")

# EIA area code -> name, for the regions (Petroleum Administration for Defense Districts).
REGIONS = {
    "NUS": "US", "R1X": "New England", "R1Y": "Central Atlantic", "R1Z": "Lower Atlantic",
    "R20": "Midwest", "R30": "Gulf Coast", "R40": "Rocky Mountain", "R50": "West Coast",
    "R5XCA": "West Coast without California",
}
MEMBERS = {
    "R1X": "connecticut maine massachusetts new-hampshire rhode-island vermont",
    "R1Y": "delaware district-of-columbia maryland new-jersey new-york pennsylvania",
    "R1Z": "florida georgia north-carolina south-carolina virginia west-virginia",
    "R20": "illinois indiana iowa kansas kentucky michigan minnesota missouri nebraska north-dakota "
           "ohio oklahoma south-dakota tennessee wisconsin",
    "R30": "alabama arkansas louisiana mississippi new-mexico texas",
    "R40": "colorado idaho montana utah wyoming",
    "R5XCA": "alaska arizona hawaii nevada oregon washington",
    "R50": "california",
}
# States with their own weekly figure (gasoline; diesel only has California).
OWN = {
    "california": "SCA", "colorado": "SCO", "florida": "SFL", "massachusetts": "SMA", "minnesota": "SMN",
    "new-york": "SNY", "ohio": "SOH", "texas": "STX", "washington": "SWA",
}
PRICE_RANGE = (1.0, 15.0)
MAX_AGE_DAYS = 21


def latest(sheets):
    """{(grade, area): (date, price)} from sheets given as lists of rows; dates already converted.

    Each sheet has a "Sourcekey" row with the series ids, a row of titles, then one row per week.
    Monthly averages come under the same ids in their own sheets; only titles that start with
    "Weekly" count. So do only series whose newest price is from the newest week, which leaves out
    discontinued ones."""
    found = {}
    for rows in sheets:
        head = next((i for i, r in enumerate(rows) if r and str(r[0]).strip().lower() == "sourcekey"), None)
        if head is None:
            continue
        for col, key in enumerate(rows[head]):
            m = SERIES.match(str(key).strip())
            if not m or not str(rows[head + 1][col]).startswith("Weekly"):
                continue
            for r in reversed(rows[head + 2:]):
                if isinstance(r[0], dt.date) and col < len(r) and isinstance(r[col], (int, float)):
                    if not PRICE_RANGE[0] <= r[col] <= PRICE_RANGE[1]:
                        raise ValueError(f"{key} on {r[0]}: ${r[col]} is not a believable price")
                    found[(GRADES[m[1]], m[2])] = (r[0], round(float(r[col]), 3))
                    break
    if not found:
        return {}
    newest = max(d for d, _ in found.values())
    return {k: v for k, v in found.items() if v[0] == newest}


def area_for(prices, grade, state, region):
    """The closest area with a price: the state itself, its region, the whole West Coast, then the US."""
    for code in (OWN.get(state), region, "R50" if region == "R5XCA" else None, "NUS"):
        if code and (grade, code) in prices:
            return code
    raise ValueError(f"No {grade} price for {state}")


def build(gas, diesel, slugs):
    region_of = {s: r for r, names in MEMBERS.items() for s in names.split()}
    missing = set(slugs) - set(region_of)
    if missing:
        raise ValueError(f"No EIA region for {sorted(missing)}")
    prices = {**gas, **diesel}
    grades = list(GRADES.values())

    def entry(pick):
        out = {}
        for g in grades:
            code = pick(g)
            out[g] = {"price": prices[(g, code)][1], "area": REGIONS.get(code, "state")}
        return out

    return {
        "format": 1,
        "source": "US Energy Information Administration, Gasoline and Diesel Fuel Update",
        "week": {"gas": max(d for d, _ in gas.values()).isoformat(), "diesel": max(d for d, _ in diesel.values()).isoformat()},
        "us": entry(lambda g: "NUS"),
        "states": {s: entry(lambda g: area_for(prices, g, s, region_of[s])) for s in sorted(slugs)},
    }


def read_xls(path):
    import xlrd
    book = xlrd.open_workbook(path)
    for sh in book.sheets():
        rows = []
        for i in range(sh.nrows):
            row = sh.row(i)
            values = [c.value if c.ctype != xlrd.XL_CELL_EMPTY else None for c in row]
            if row and row[0].ctype in (xlrd.XL_CELL_DATE, xlrd.XL_CELL_NUMBER):
                values[0] = xlrd.xldate_as_datetime(row[0].value, book.datemode).date()
            rows.append(values)
        yield rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--work", default="work")
    ap.add_argument("--today", type=dt.date.fromisoformat, default=dt.date.today())
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    os.makedirs(a.work, exist_ok=True)
    got = {}
    for kind, urls in FILES.items():
        sheets = []
        for url in urls:
            path = os.path.join(a.work, url.rsplit("/", 1)[1])
            if not os.path.exists(path):
                # curl, because eia.gov answers 403 to Python's own downloader with a made-up client name.
                subprocess.run(["curl", "-fsSL", "--retry", "3", "--max-time", "120", "-o", path + ".tmp", url], check=True)
                os.replace(path + ".tmp", path)
            sheets += read_xls(path)
        got[kind] = latest(sheets)
        if not got[kind]:
            sys.exit(f"No {kind} prices found: did EIA change the files?")
        week = max(d for d, _ in got[kind].values())
        if (a.today - week).days > MAX_AGE_DAYS:
            sys.exit(f"Newest {kind} prices are from {week}, more than {MAX_AGE_DAYS} days old")
        print(f"{kind}: {len(got[kind])} prices for the week of {week}")
    here = os.path.dirname(os.path.abspath(__file__))
    slugs = [s["slug"] for s in json.load(open(os.path.join(here, "..", "states.json")))["states"]]
    out = build(got["gas"], got["diesel"], slugs)
    with open(os.path.join(a.out, "fuel-prices.json"), "w") as f:
        json.dump(out, f, separators=(",", ":"))


if __name__ == "__main__":
    main()
