#!/usr/bin/env python3
"""
Towns and counties whose own police write far more traffic tickets than is normal for their state,
for the app's heavy-ticketing map layer. One small file per state.

Tickets, one full calendar year, by the police department that wrote them (states with real counts only):
  * Virginia: DCJS "Driver Pre-aggregated Dataset" (Appendix U of the yearly Community Policing Act traffic
    stop report): one row per stop. A stop that ended in a citation or summons counts as one ticket.
    Only the agency and the outcome are read, nothing about drivers.
  * New York: NYS DMV "Traffic Tickets Issued: Four Year Window" (data.ny.gov q4hy-kbtf), counted by agency
    and court on their server. One stop can give several tickets.
The two states count differently, so an area is only ever compared with its own state.

How an area is rated:
  1. Town, village and city police are matched to their Census outline, sheriffs and county police to their
     county. State police, campus, airport, park and transit police are left out: they don't cover one town.
  2. Each area's daily miles driven come from FHWA HPMS, the traffic counts the crash hotspots use (all roads
     but local streets). A county's miles are the whole county's, since its officers may work all of it.
  3. The state's average is all those tickets over all the state's miles. An area is listed when
     (tickets + PRIOR) / (expected + PRIOR) is at least FLAG_X, with at least MIN_TICKETS tickets. PRIOR
     pulls places with very little traffic toward the average.
Per mile driven, not per resident, so a small town on a busy highway isn't listed for its traffic alone.

Writes to --out:
    ticket-areas-<slug>.json.gz   {"format": 1, "region", "name", "year", "counts": "tickets"|"stops",
                                   "source", "areas": [{"id", "name", "kind": "town"|"county", "x",
                                   "tickets", "bbox", "rings": [[lat, lon, ...]]}]}
    ticket-areas-index.json       per state: year, counts, listed areas, agencies that weren't matched; and
                                  "failed", the states whose data couldn't be read (their published file stays)
A county's rings leave out the towns inside it that have their own police (even-odd, so holes work).

    python3 scripts/build_ticket_areas.py --out out --work work [--states virginia,new-york] [--report report.csv]
Needs numpy and shapely.
"""
import argparse
import collections
import concurrent.futures
import csv
import gzip
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_hotspots as hot  # noqa: E402
from build_cell_sites import UA, fetch, read_dbf, read_shp_polygons  # noqa: E402

FLAG_X = 2.0
MIN_TICKETS = 500
PRIOR = 100.0        # tickets
TOLERANCE_DEG = 0.0005  # ~50 m
MAX_MISSING = 0.03   # more than this share of local tickets without an outline fails the build

DCJS_PAGE = "https://www.dcjs.virginia.gov/content/community-policing-reports"
# DCJS files each year's report in new folders, so this address is changed by hand once a year (autumn).
VA_YEAR = 2025
VA_URL = ("https://www.dcjs.virginia.gov/sites/dcjs.virginia.gov/files/publications/research/pedestrian/2026/"
          "Traffic%20Report/Appendix%20U%202026%20Driver%20Pre-aggregated%20Dataset.xlsx")
NY_URL = "https://data.ny.gov/resource/q4hy-kbtf.json"

CENSUS = "https://www2.census.gov/geo/tiger/GENZ{y}/shp/cb_{y}_us_{layer}_500k.zip"

# One police department (or several that share a place): where it works and what it wrote.
# kind: "place" (city, town or village of the Census places file), "cousub" (a New York town) or "county".
Agency = collections.namedtuple("Agency", "kind name county tickets")


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# ---------- Virginia ----------

CELL = re.compile(rb'<c r="([A-Z]+)\d+"[^>]*?(?:/>|>(?:<is><t[^>]*>(.*?)</t></is>|<v>(.*?)</v>)?</c>)', re.S)


def xlsx_records(f, chunk=1 << 22):
    """Rows of a worksheet as {column letters: raw bytes}, read as a stream: DCJS's sheet is 2 GB unzipped."""
    buf = b""
    while True:
        more = f.read(chunk)
        *rows, buf = (buf + more).split(b"</row>")
        for row in rows:
            yield {m[1]: m[2] if m[2] is not None else m[3] or b"" for m in CELL.finditer(row)}
        if not more:
            return


def virginia_stops(path):
    """Counter of (agency, locality type, county or city, outcome), and the calendar years in the file."""
    out, years = collections.Counter(), set()
    with zipfile.ZipFile(path) as z:
        for sheet in sorted(n for n in z.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)):
            with z.open(sheet) as f:
                rows = xlsx_records(f)
                head = {v.decode(): k for k, v in next(rows).items()}  # each sheet has its own header
                cols = [head[c] for c in ("Agency", "LocalityType", "CountyCity", "ActionTaken")]
                year = head["Year"]
                for r in rows:
                    if len(r) > 1:
                        out[tuple(r.get(c, b"") for c in cols)] += 1
                        years.add(r.get(year, b""))
    return ({tuple(html.unescape(v.decode()).replace("\u2019", "'") for v in k): n for k, n in out.items()},
            {int(float(y)) for y in years if y})


VA_NAMES = {"York - Poquoson Sheriff's Office": "York"}


def virginia_agencies(counts):
    """[Agency] from the counts; a citation or summons ("S") is a ticket."""
    out = []
    for (agency, locality, where, action), n in counts.items():
        if action != "S" or locality not in ("CITY", "TOWN", "COUNTY"):
            continue
        if where.lower().endswith(" city") or locality == "CITY":  # independent cities, some coded as towns
            out.append(Agency("place", re.sub(r"\s+city$", "", where, flags=re.I), None, n))
        elif locality == "COUNTY":
            out.append(Agency("county", VA_NAMES.get(agency, re.sub(r"\s+County$", "", where)), None, n))
        else:
            out.append(Agency("place", re.sub(r"\s+Police Department$", "", agency), re.sub(r"\s+County$", "", where), n))
    return out


def virginia(work):
    counts, years = virginia_stops(fetch([VA_URL], os.path.join(work, f"va-stops-{VA_YEAR}.xlsx")))
    if years != {VA_YEAR}:
        raise ValueError(f"Virginia's file covers {years}, not {VA_YEAR}")
    if sum(counts.values()) < 500_000:
        raise ValueError("Virginia's file has too few stops; its columns may have changed")
    return {"year": VA_YEAR, "counts": "stops", "agencies": virginia_agencies(counts),
            "source": f"Virginia DCJS, Community Policing Act traffic stop data, {VA_YEAR}", "url": DCJS_PAGE}


# ---------- New York ----------

# Agencies whose name doesn't say what they cover the usual way ("TOWN OF AMHERST PD").
NY_NAMES = {
    "NEW YORK CITY POLICE DEPARTMENT": ("place", "New York"),
    "BUFFALO POLICE DEPARTMENT": ("place", "Buffalo"),
    "YONKERS PD TRAFFIC DIVISION": ("place", "Yonkers"),
    "CASSADAGA PD": ("place", "Cassadaga"),
    "CITY OF LONG BEACH CTR PD": ("place", "Long Beach"),
    "CITY OF JOHNSON PD": ("place", "Johnson City"),  # a village
    "TOWN OF EAST AURORA PD": ("place", "East Aurora"),  # a village
    "VILLAGE OF ROCKVILLE CENTER PD": ("place", "Rockville Centre"),
    "VILLAGE OF WAPPINGERS FLS PD": ("place", "Wappingers Falls"),
    "VILLAGE OF CLIFTON SPRGS PD": ("place", "Clifton Springs"),
    "VILLAGE OF MT MORRIS PD": ("place", "Mount Morris"),
    "VILLAGE OF LAKEWOOD-BUSTI PD": ("place", "Lakewood"),
    "VILLAGE OF HEAD OF HARBOR PD": ("place", "Head of the Harbor"),
    "VILLAGE OF NISSEQUOQUE PD": ("place", "Nissequogue"),
    "TOWN OF POUNDRIDGE PD": ("cousub", "Pound Ridge"),
    # Really a police district with no outline of its own, bigger than the place it's named for.
    "VILLAGE OF PORT WASHINGTON PD": None,
}


def ny_agency(name):
    """(kind, place name) of a New York agency, or None for state, campus, park and other police."""
    n = re.sub(r"\s+", " ", name).strip().upper()
    if n in NY_NAMES:
        return NY_NAMES[n]
    m = re.fullmatch(r"(VILLAGE|TOWN|CITY) OF (.+?) (?:PD|POLICE DEPT|CONSTABLES|CONSTABULARY)", n)
    if m:
        place = re.sub(r"^MT ", "MOUNT ", m[2])
        return ("cousub" if m[1] == "TOWN" else "place", place.title())
    m = re.fullmatch(r"COUNTY OF (.+?)(?: COUNTY)? (?:PD|SHERIFF)", n)
    return ("county", m[1].title()) if m else None


def court_county(court):
    """"Allegany County, Town of Angelica" -> "Allegany"."""
    m = re.match(r"(.+?) County\b", court or "")
    return m[1] if m else None


def new_york_agencies(rows):
    """[Agency] from {police_agency, court, n} rows. The courts tell towns with the same name apart."""
    tickets, courts = collections.Counter(), collections.defaultdict(collections.Counter)
    for r in rows:
        key = ny_agency(r.get("police_agency") or "")
        if key:
            tickets[key, r["police_agency"]] += int(r["n"])
            if c := court_county(r.get("court")):
                courts[key, r["police_agency"]][c] += int(r["n"])
    return [Agency(k[0][0], k[0][1], courts[k].most_common(1)[0][0] if courts[k] else None, n) for k, n in tickets.items()]


def soda(url, **query):
    url += "?" + urllib.parse.urlencode({"$" + k: v for k, v in query.items()})
    for i in range(5):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=180) as r:
                return json.load(r)
        except Exception as e:  # the server drops some connections
            err = e
            log(f"  retry {i + 1}: {e}")
            time.sleep(5 * (i + 1))
    raise IOError(f"couldn't read {url}: {err}")


def new_york(work):
    months = collections.Counter((r["violation_year"], r["violation_month"])[0] for r in
                                 soda(NY_URL, select="violation_year,violation_month,count(*) as n",
                                      group="violation_year,violation_month", having="n > 50000", limit=1000))
    year = max(int(y) for y, n in months.items() if n == 12)  # the newest full year
    rows = soda(NY_URL, select="police_agency,court,count(*) as n", where=f"violation_year='{year}'",
                group="police_agency,court", limit=200000)
    if sum(int(r["n"]) for r in rows) < 1_000_000:
        raise ValueError("New York's data has too few tickets; its columns may have changed")
    return {"year": year, "counts": "tickets", "agencies": new_york_agencies(rows),
            "source": f"New York State DMV, Traffic Tickets Issued, {year}", "url": "https://data.ny.gov/d/q4hy-kbtf"}


STATES = {"virginia": (51, virginia), "new-york": (36, new_york)}


# ---------- outlines ----------

def load(layer, work):
    urls = [CENSUS.format(y=y, layer=layer) for y in (2025, 2024)]
    with zipfile.ZipFile(fetch(urls, os.path.join(work, f"census-{layer}.zip"))) as z:
        shp = next(n for n in z.namelist() if n.endswith(".shp"))
        return list(zip(read_dbf(z.read(shp[:-4] + ".dbf")), read_shp_polygons(z.read(shp))))


def polygon(rings):
    """Shapefile rings (holes included) as one shape."""
    import shapely
    out = shapely.Polygon()
    for r in sorted((shapely.make_valid(shapely.Polygon(r)) for r in rings if len(r) >= 4), key=lambda p: -p.area):
        out = out.symmetric_difference(r)
    return out


def plain(name):
    return re.sub(r"[^a-z]", "", re.sub(r"\b(saint|st)\b\.?", "st", name.lower()))


class Outlines:
    """A state's incorporated places, county subdivisions and counties, by name."""

    def __init__(self, fips, layers):
        self.counties, self.places, self.cousubs, self.shapes = {}, collections.defaultdict(list), {}, {}
        for rec, rings in layers["county"]:
            if rec["STATEFP"] == fips and rec["LSAD"] == "06":  # Virginia's independent cities are places here
                self.counties[plain(rec["NAME"])] = (rec["NAME"], rings)
        for rec, rings in layers["place"]:
            if rec["STATEFP"] == fips and rec["LSAD"] != "57":  # not census-designated places
                self.places[plain(rec["NAME"])].append((rec["NAME"], rings))
        for rec, rings in layers["cousub"]:
            if rec["STATEFP"] == fips and rec["LSAD"] == "43":  # towns
                self.cousubs[plain(rec["NAME"]), plain(rec["NAMELSADCO"].removesuffix(" County"))] = (rec["NAME"], rings)

    def shape(self, kind, name, rings):
        key = (kind, name, tuple(rings[0][0]))
        if key not in self.shapes:
            self.shapes[key] = polygon(rings)
        return self.shapes[key]

    def find(self, a):
        """(kind, display name, shape) for an agency, or None."""
        n, county = plain(a.name), plain(a.county or "")
        if a.kind == "county":
            hits = [self.counties[n]] if n in self.counties else []
        elif a.kind == "place":
            hits = self.places.get(n, [])
        else:
            hits = [self.cousubs[n, county]] if (n, county) in self.cousubs else [v for k, v in self.cousubs.items() if k[0] == n]
        if len(hits) > 1 and county in self.counties:
            home = self.shape("county", *self.counties[county])
            hits = [h for h in hits if self.shape(a.kind, *h).representative_point().within(home)]
        if len(hits) != 1:
            return None
        return a.kind, hits[0][0], self.shape(a.kind, *hits[0])


# ---------- rating ----------

def daily_miles(rows):
    """Points on the road with the daily miles driven around them, from raw HPMS rows."""
    lons, lats, miles = [], [], []
    for r in rows:
        line = r.get("line") or {}
        parts = [line.get("coordinates")] if line.get("type") == "LineString" else line.get("coordinates") or []
        pts = [p for part in parts if part for p in part]
        v = float(r.get("aadt") or 0) * float(r.get("sectionlength") or 0)
        if not pts or v <= 0:
            continue
        # Most sections are a tenth of a mile; a long one is shared out over its points.
        step = pts if len(pts) < 20 else pts[::len(pts) // 10]
        for p in step:
            lons.append(p[0]), lats.append(p[1]), miles.append(v / len(step))
    return lons, lats, miles


def rate(agencies, outlines, roads):
    """([area dicts, listed or not], state average in tickets per million miles, [(unmatched agency)])."""
    import numpy as np
    import shapely
    lons, lats, miles = (np.asarray(v, dtype=float) for v in roads)
    points = shapely.points(lons, lats)
    tree = shapely.STRtree(points)
    areas, missing = {}, []
    for a in agencies:
        hit = outlines.find(a)
        if hit is None:
            missing.append(a)
            continue
        kind, name, shape = hit
        spot = shape.representative_point()
        area = areas.setdefault((kind == "county", name, round(spot.x, 3), round(spot.y, 3)),
                                {"kind": "county" if kind == "county" else "town", "name": name, "shape": shape, "tickets": 0})
        area["tickets"] += a.tickets
    average = sum(a["tickets"] for a in areas.values()) / (miles.sum() * 365)
    towns = [a["shape"] for a in areas.values() if a["kind"] == "town"]
    for a in areas.values():
        a["miles"] = float(miles[tree.query(a["shape"], predicate="contains")].sum())
        expected = a["miles"] * 365 * average
        a["x"] = (a["tickets"] + PRIOR) / (expected + PRIOR)
        a["listed"] = a["miles"] > 0 and a["tickets"] >= MIN_TICKETS and a["x"] >= FLAG_X
    # On the map a place belongs to its own police, so towns are cut out of counties, and villages out of towns.
    index = shapely.STRtree(towns)
    for a in areas.values():
        if a["listed"]:
            inner = [towns[i] for i in index.query(a["shape"], predicate="intersects")
                     if towns[i] is not a["shape"] and towns[i].area < a["shape"].area]
            a["outline"] = a["shape"].difference(shapely.union_all(inner)) if inner else a["shape"]
    return list(areas.values()), average * 1e6, missing


def rings_of(shape):
    """[[lat, lon, ...], ...] simplified to about 50 m, tiny slivers dropped."""
    out = []
    for p in getattr(shape.simplify(TOLERANCE_DEG), "geoms", None) or [shape.simplify(TOLERANCE_DEG)]:
        if p.geom_type != "Polygon" or p.area < 1e-5:  # about a tenth of a square km
            continue
        out += [[round(v, 4) for x, y in r.coords for v in (y, x)] for r in (p.exterior, *p.interiors)]
    return out


def document(slug, name, data, areas):
    listed = []
    for a in sorted((a for a in areas if a["listed"]), key=lambda a: -a["x"]):
        rings = rings_of(a["outline"])
        if not rings:
            continue
        lats, lons = [v for r in rings for v in r[::2]], [v for r in rings for v in r[1::2]]
        label = f"{a['name']} County" if a["kind"] == "county" else a["name"]
        listed.append({"id": f"{slug}-{a['kind']}-{plain(a['name'])}-{round(min(lats) * 100)}", "name": label,
                       "kind": a["kind"], "x": round(a["x"], 1), "tickets": a["tickets"], "bbox": [min(lats), min(lons), max(lats), max(lons)], "rings": rings})
    return {"format": 1, "region": slug, "name": name, "year": data["year"], "counts": data["counts"],
            "source": data["source"], "url": data["url"],
            "rule": f"local police with at least {FLAG_X:g} times the state's average tickets per mile driven, and {MIN_TICKETS} tickets",
            "areas": listed}


def build_state(slug, data, roads, layers, out, index):
    """Writes a state's file, adds it to the index and returns its rows for the report."""
    code, name = STATES[slug][0], hot.FIPS[STATES[slug][0]][0]
    areas, average, missing = rate(data["agencies"], Outlines(f"{code:02d}", layers), daily_miles(roads))
    local, lost = sum(a.tickets for a in data["agencies"]), sum(a.tickets for a in missing)
    names = sorted(f"{a.kind} {a.name} ({a.county}): {a.tickets}" for a in missing)
    if lost > MAX_MISSING * local:
        raise ValueError(f"too many tickets without an outline: {names}")
    doc = document(slug, name, data, areas)
    body = gzip.compress(json.dumps(doc, separators=(",", ":")).encode(), mtime=0)
    with open(os.path.join(out, f"ticket-areas-{slug}.json.gz"), "wb") as f:
        f.write(body)
    index[slug] = {"year": data["year"], "counts": data["counts"], "local_tickets": local, "areas": len(areas),
                   "listed": len(doc["areas"]), "per_million_miles": round(average, 1), "bytes": len(body), "missing": names}
    log(f"{name} {data['year']}: {len(doc['areas'])} of {len(areas)} areas listed, {len(body) >> 10} KB; "
        f"{lost} of {local} tickets without an outline")
    return [{"state": slug, **{k: a[k] for k in ("name", "kind", "tickets", "miles", "x", "listed")}} for a in areas]


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--states", default="all", help="all, or slugs separated by commas")
    p.add_argument("--out", default="out")
    p.add_argument("--work", default="work")
    p.add_argument("--report", help="also write every area's figures, listed or not, to this CSV file")
    args = p.parse_args()
    os.makedirs(args.out, exist_ok=True)
    os.makedirs(args.work, exist_ok=True)
    want = list(STATES) if args.states == "all" else args.states.split(",")

    layers = {k: load(k, args.work) for k in ("place", "cousub", "county")}
    index, report, failed = {}, [], []
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        roads = {s: pool.submit(hot.fetch_sections, STATES[s][0], args.work) for s in want}
        tickets = {s: pool.submit(STATES[s][1], args.work) for s in want}
        for slug in want:
            try:
                rows = build_state(slug, tickets[slug].result(), roads[slug].result(), layers, args.out, index)
            except Exception as e:
                log(f"{slug}: FAILED, keeping what's published ({type(e).__name__}: {e})")
                failed.append(slug)
                continue
            report += rows
    with open(os.path.join(args.out, "ticket-areas-index.json"), "w") as f:
        json.dump({"states": index, "failed": failed}, f, indent=1)
    if args.report:
        with open(args.report, "w", newline="") as f:
            w = csv.DictWriter(f, ["state", "name", "kind", "tickets", "miles", "x", "listed"])
            w.writeheader()
            w.writerows({k: round(v, 2) if isinstance(v, float) else v for k, v in r.items()} for r in sorted(report, key=lambda r: -r["x"]))
    if len(failed) == len(want):
        sys.exit(1)


if __name__ == "__main__":
    main()
