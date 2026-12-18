#!/usr/bin/env python3
"""
High-crime cities for the app's route card, spoken heads-up and parking reminder.

Cities: the FBI's yearly "Offenses Known to Law Enforcement by State by City" table (Crime in the
United States Table 8, from the Crime Data Explorer) gives each city police department's population,
violent crimes and motor vehicle thefts. Rates per 100,000 are compared with the national rates from
the FBI's yearly estimates file. A city is kept when it has at least MIN_POP people and its violent
crime or vehicle theft rate is at least FLAG_X times the national rate (small towns are left out so
a handful of crimes can't make one look dangerous).

Metro areas: legal/theft-metros.csv is a hand-kept list of the metro areas with the highest vehicle
theft rates in NICB's yearly "Hot Spots" report (NICB publishes no data file).

Outlines come from the US Census cartographic boundary files (cities = places, townships = county
subdivisions, metros = CBSAs), simplified to about 50 m. Writes:

    crime-cities.json        {"format": 1, "year", "national": {"violent", "theft"}, "source", "areas": [
                              {"id", "name", "state", "kind": "place"|"metro", "pop", "violent", "theft",
                               "violentX", "theftX", "bbox", "rings": [[lat, lon, ...]], ["year", "source"]}]}
    crime-cities-index.json  counts, the cutoffs, and cities whose name wasn't found in the Census files

    python3 scripts/build_crime.py --out out --work work [--year 2025]
"""
import argparse
import csv
import datetime
import hashlib
import json
import os
import re
import sys
import urllib.parse
import urllib.request
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from build_cell_sites import UA, fetch, read_dbf, read_shp_polygons  # noqa: E402
from build_city_laws import FIPS, TOLERANCE_DEG, simplify  # noqa: E402

CDE = "https://cde.ucr.cjis.gov/LATEST/s3/signedurl"
TABLE_ZIP = "cius/{y}/offenses-known-to-le-{y}.zip"
ESTIMATES = "additional-datasets/srs/estimated_crimes_1979_{y}.csv"  # really an .xlsx
PLACE_URLS = [
    "https://www2.census.gov/geo/tiger/GENZ2024/shp/cb_2024_us_place_500k.zip",
    "https://www2.census.gov/geo/tiger/GENZ2023/shp/cb_2023_us_place_500k.zip",
]
COUSUB_URLS = [
    "https://www2.census.gov/geo/tiger/GENZ2024/shp/cb_2024_us_cousub_500k.zip",
    "https://www2.census.gov/geo/tiger/GENZ2023/shp/cb_2023_us_cousub_500k.zip",
]
CBSA_URLS = [
    "https://www2.census.gov/geo/tiger/GENZ2024/shp/cb_2024_us_cbsa_500k.zip",
    "https://www2.census.gov/geo/tiger/GENZ2023/shp/cb_2023_us_cbsa_500k.zip",
]
MIN_POP = 25_000
FLAG_X = 2.0
# More than this share of flagged cities without an outline fails the build (a format change upstream).
MAX_MISSING = 0.1

STATES = {"Alabama": "AL", "Alaska": "AK", "Arizona": "AZ", "Arkansas": "AR", "California": "CA", "Colorado": "CO",
          "Connecticut": "CT", "Delaware": "DE", "District of Columbia": "DC", "Florida": "FL", "Georgia": "GA",
          "Hawaii": "HI", "Idaho": "ID", "Illinois": "IL", "Indiana": "IN", "Iowa": "IA", "Kansas": "KS",
          "Kentucky": "KY", "Louisiana": "LA", "Maine": "ME", "Maryland": "MD", "Massachusetts": "MA",
          "Michigan": "MI", "Minnesota": "MN", "Mississippi": "MS", "Missouri": "MO", "Montana": "MT",
          "Nebraska": "NE", "Nevada": "NV", "New Hampshire": "NH", "New Jersey": "NJ", "New Mexico": "NM",
          "New York": "NY", "North Carolina": "NC", "North Dakota": "ND", "Ohio": "OH", "Oklahoma": "OK",
          "Oregon": "OR", "Pennsylvania": "PA", "Rhode Island": "RI", "South Carolina": "SC", "South Dakota": "SD",
          "Tennessee": "TN", "Texas": "TX", "Utah": "UT", "Vermont": "VT", "Virginia": "VA", "Washington": "WA",
          "West Virginia": "WV", "Wisconsin": "WI", "Wyoming": "WY"}

# FBI agency name -> (Census file, Census name) where the plain name doesn't match.
ALIASES = {
    ("NJ", "Camden County Police Department"): ("place", "Camden"),
    ("NV", "Las Vegas Metropolitan Police Department"): ("place", "Las Vegas"),
    ("HI", "Honolulu"): ("place", "Urban Honolulu"),
    ("TN", "Metropolitan Nashville Police Department"): ("place", "Nashville-Davidson metropolitan government (balance)"),
    ("TN", "Nashville Metropolitan"): ("place", "Nashville-Davidson metropolitan government (balance)"),
    ("FL", "Lake Worth"): ("place", "Lake Worth Beach"),
    ("NC", "Charlotte-Mecklenburg"): ("place", "Charlotte"),
    ("NJ", "Orange City"): ("cousub", "City of Orange township"),
    ("KY", "Louisville Metro"): ("place", "Louisville/Jefferson County metro government (balance)"),
}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def cde_get(key, path):
    """A Crime Data Explorer file: ask for a signed S3 link, then download it (cached)."""
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return path
    url = CDE + "?" + urllib.parse.urlencode({"key": key})
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=60) as r:
        signed = json.load(r).get(key)
    if not signed:
        raise FileNotFoundError(key)
    return fetch([signed], path)


def xlsx_rows(data):
    """Rows of the first sheet of an .xlsx (bytes) as lists of values (str / float / None). Stdlib only."""
    import xml.etree.ElementTree as ET
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    z = zipfile.ZipFile(__import__("io").BytesIO(data))
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", ns):
            shared.append("".join(t.text or "" for t in si.iter("{%s}t" % ns["m"])))
    sheet = sorted(n for n in z.namelist() if n.startswith("xl/worksheets/sheet"))[0]
    out = []
    for row in ET.fromstring(z.read(sheet)).iter("{%s}row" % ns["m"]):
        vals = {}
        for c in row.findall("m:c", ns):
            col = 0
            for ch in re.match(r"[A-Z]+", c.get("r")).group(0):
                col = col * 26 + ord(ch) - 64
            t = c.get("t")
            v = c.find("m:v", ns)
            if t == "s" and v is not None:
                val = shared[int(v.text)]
            elif t == "inlineStr":
                val = "".join(x.text or "" for x in c.iter("{%s}t" % ns["m"]))
            elif v is not None and v.text is not None:
                try:
                    val = float(v.text)
                except ValueError:
                    val = v.text
            else:
                val = None
            vals[col - 1] = val
        out.append([vals.get(i) for i in range(max(vals) + 1)] if vals else [])
    return out


def find_year(work, want):
    """The newest year with a city table (or [want]); returns (year, path to the zip)."""
    years = [want] if want else [datetime.date.today().year - k for k in (1, 2, 3)]
    for y in years:
        try:
            return y, cde_get(TABLE_ZIP.format(y=y), os.path.join(work, f"offenses-{y}.zip"))
        except (FileNotFoundError, RuntimeError) as e:
            log(f"No {y} city table: {e}")
    raise SystemExit("No FBI city table found")


def national(work, year):
    """National violent crime and vehicle theft rates per 100,000 for [year] from the FBI estimates."""
    data = open(cde_get(ESTIMATES.format(y=year), os.path.join(work, f"estimates-{year}.xlsx")), "rb").read()
    rows = xlsx_rows(data) if data[:2] == b"PK" else list(csv.reader(data.decode("utf-8-sig").splitlines()))
    head = [str(h).strip() for h in rows[0]]
    for r in rows[1:]:
        d = dict(zip(head, r))
        if str(d.get("year", "")).split(".")[0] == str(year) and not d.get("state_abbr"):
            pop = float(d["population"])
            return float(d["violent_crime"]) / pop * 1e5, float(d["motor_vehicle_theft"]) / pop * 1e5
    raise SystemExit(f"No national row for {year} in the estimates file")


def read_cities(table_zip):
    """Table 8 rows: (state code, city, population, violent, vehicle theft)."""
    z = zipfile.ZipFile(table_zip)
    name = next(n for n in z.namelist() if re.search(r"Table_8_.*by_City.*\.xlsx$", n))
    rows = xlsx_rows(z.read(name))
    head = next(i for i, r in enumerate(rows) if r and str(r[0]).strip() == "State")
    cols = [re.sub(r"\s+", " ", str(c or "")).strip().lower() for c in rows[head]]

    def col(prefix):
        return next(i for i, c in enumerate(cols) if c.startswith(prefix))
    ci, cp, cv, ct = col("city"), col("population"), col("violent crime"), col("motor vehicle theft")
    out, state = [], None
    for r in rows[head + 1:]:
        if not r or len(r) <= ct:
            continue
        s = re.sub(r"\d+$", "", str(r[0] or "")).strip()
        if s in STATES:
            state = STATES[s]
        elif s:
            continue  # footnotes
        if state is None or not isinstance(r[cp], float) or r[ci] is None:
            continue
        city = re.sub(r"[\d,]+$", "", str(r[ci])).strip()
        num = lambda x: x if isinstance(x, float) else None  # noqa: E731
        out.append((state, city, int(r[cp]), num(r[cv]), num(r[ct])))
    return out


def flag(cities, nat_v, nat_t):
    """Cities with MIN_POP+ people and violent crime or vehicle theft at FLAG_X+ times the national rate."""
    out = []
    for state, city, pop, v, t in cities:
        if pop < MIN_POP:
            continue
        vr = v / pop * 1e5 if v is not None else None
        tr = t / pop * 1e5 if t is not None else None
        vx = vr / nat_v if vr is not None else None
        tx = tr / nat_t if tr is not None else None
        if (vx or 0) >= FLAG_X or (tx or 0) >= FLAG_X:
            out.append({"state": state, "city": city, "pop": pop, "violent": vr, "theft": tr, "violentX": vx, "theftX": tx})
    return out


def load(urls, work, name):
    z = zipfile.ZipFile(fetch(urls, os.path.join(work, name)))
    shp = next(n for n in z.namelist() if n.endswith(".shp"))
    dbf = next(n for n in z.namelist() if n.endswith(".dbf"))
    return read_dbf(z.read(dbf)), read_shp_polygons(z.read(shp))


def index_of(recs, polys, names=("NAME",)):
    """(state, lowercased name) -> biggest outline."""
    idx = {}
    for rec, rings in zip(recs, polys):
        st = rec.get("STUSPS") or FIPS.get(rec.get("STATEFP", ""), "")
        size = sum(len(r) for r in rings)
        for f in names:
            n = (rec.get(f) or "").strip().lower()
            if n and ((st, n) not in idx or size > idx[(st, n)][1]):
                idx[(st, n)] = (rings, size)
    return idx


def match(state, city, places, cousubs):
    """The outline for an FBI city name, or None."""
    kind, name = ALIASES.get((state, city), (None, city))
    n = name.lower()
    if kind == "place" or kind is None:
        if (state, n) in places:
            return places[(state, n)][0]
    if kind == "cousub":
        return cousubs[(state, n)][0] if (state, n) in cousubs else None
    if kind is None:
        # "Cheltenham Township", "Brighton Town": county subdivisions first ("Cheltenham township").
        if re.search(r"\s(township|town)$", n):
            for key in (n, re.sub(r"(charter )?township$", "charter township", n)):
                if (state, key) in cousubs:
                    return cousubs[(state, key)][0]
        base = re.sub(r"\s+(police department|city|town|village|borough)$", "", n)
        if (state, base) in places:
            return places[(state, base)][0]
        # "Indianapolis city (balance)", "Augusta-Richmond County consolidated government (balance)"
        hits = [v for (s, k), v in places.items() if s == state and (k.startswith(base + " ") or k.startswith(base + "-"))
                and "(balance)" in k]
        if hits:
            return max(hits, key=lambda v: v[1])[0]
        # Townships (PA, NJ, MI): county subdivisions, by "Cheltenham township" or "Cheltenham".
        for key in (n, base, re.sub(r"\s+(charter )?township$", "", n)):
            if (state, key) in cousubs:
                return cousubs[(state, key)][0]
    return None


def area(aid, name, state, kind, rings):
    rings = [simplify(r, TOLERANCE_DEG) for r in rings]
    rings = [r for r in rings if len(r) >= 4]
    if not rings:
        return None
    lats = [y for r in rings for _, y in r]
    lons = [x for r in rings for x, _ in r]
    return {"id": aid, "name": name, "state": state, "kind": kind,
            "bbox": [round(min(lats), 4), round(min(lons), 4), round(max(lats), 4), round(max(lons), 4)],
            "rings": [[round(v, 4) for x, y in r for v in (y, x)] for r in rings]}


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def r1(x):
    return round(x, 1) if x is not None else None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    ap.add_argument("--metros", default=os.path.join(root, "legal", "theft-metros.csv"))
    ap.add_argument("--out", default="out")
    ap.add_argument("--work", default="work")
    ap.add_argument("--year", type=int, default=None, help="FBI data year (default: newest published)")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    os.makedirs(a.work, exist_ok=True)

    year, table = find_year(a.work, a.year)
    nat_v, nat_t = national(a.work, year)
    cities = read_cities(table)
    flagged = flag(cities, nat_v, nat_t)
    log(f"{year}: {len(cities)} cities, national violent {nat_v:.1f} / theft {nat_t:.1f} per 100k, {len(flagged)} flagged")

    precs, ppolys = load(PLACE_URLS, a.work, "places.zip")
    places = index_of(precs, ppolys)
    crecs, cpolys = load(COUSUB_URLS, a.work, "cousubs.zip")
    cousubs = index_of(crecs, cpolys, ("NAME", "NAMELSAD"))
    source = f"FBI Crime Data Explorer, Crime in the United States {year} Table 8"
    areas, missing = [], []
    for c in flagged:
        rings = match(c["state"], c["city"], places, cousubs)
        if rings is None:
            missing.append(f"{c['state']} {c['city']}")
            continue
        label = ALIASES.get((c["state"], c["city"]), (None, None))[1] or c["city"]
        label = re.sub(r"^City of (.+) township$", r"\1", label)
        label = re.sub(r"\s+(metropolitan government|metro government|city|consolidated government).*\(balance\)$", "", label)
        label = re.sub(r"^Urban ", "", re.sub(r"\s+(County )?Police Department$", "", label))
        ar = area(f"{c['state'].lower()}-place-{slug(c['city'])}", label, c["state"], "place", rings)
        if ar:
            ar.update(pop=c["pop"], violent=r1(c["violent"]), theft=r1(c["theft"]),
                      violentX=r1(c["violentX"]), theftX=r1(c["theftX"]))
            areas.append(ar)

    # NICB metro hot spots (hand-kept).
    metro_missing = []
    if os.path.exists(a.metros):
        rows = [r for r in csv.DictReader(open(a.metros, newline="")) if r.get("cbsa")]
        if rows:
            mrecs, mpolys = load(CBSA_URLS, a.work, "cbsa.zip")
            cbsa = {rec.get("NAME", "").strip(): rings for rec, rings in zip(mrecs, mpolys)}
            for r in rows:
                rings = cbsa.get(r["cbsa"])
                if rings is None:
                    metro_missing.append(r["cbsa"])
                    continue
                rate = float(r["theft_per_100k"])
                ar = area(f"metro-{slug(r['cbsa'])}", r["name"], r["state"], "metro", rings)
                if ar:
                    ar.update(pop=None, violent=None, theft=r1(rate), violentX=None, theftX=r1(rate / nat_t),
                              year=int(r["year"]), source=r["source"])
                    areas.append(ar)

    doc = {"format": 1, "year": year, "national": {"violent": r1(nat_v), "theft": r1(nat_t)},
           "minPop": MIN_POP, "flagX": FLAG_X, "source": source,
           "note": "Citywide yearly rates from FBI Uniform Crime Reporting, not neighborhoods; outlines from US Census "
                   "cartographic boundary files (public domain); metro areas from NICB Hot Spots.",
           "areas": sorted(areas, key=lambda x: x["id"])}
    body = json.dumps(doc, separators=(",", ":"))
    with open(os.path.join(a.out, "crime-cities.json"), "w") as f:
        f.write(body)
    index = {"year": year, "cities": len(cities), "flagged": len(flagged),
             "areas": len(areas), "missing": missing, "metroMissing": metro_missing,
             "national": doc["national"], "bytes": len(body), "sha256": hashlib.sha256(body.encode()).hexdigest()}
    with open(os.path.join(a.out, "crime-cities-index.json"), "w") as f:
        json.dump(index, f, indent=1)
    log(json.dumps({k: v for k, v in index.items()}, indent=1))
    if metro_missing:
        raise SystemExit(f"Metro names not found in the Census CBSA file: {metro_missing}")
    if flagged and len(missing) > MAX_MISSING * len(flagged):
        raise SystemExit(f"{len(missing)} of {len(flagged)} flagged cities had no outline")


if __name__ == "__main__":
    main()
