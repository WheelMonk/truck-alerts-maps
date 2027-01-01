#!/usr/bin/env python3
"""Builds deer-<state>.txt.gz: the stretches of road where deer and other animals are hit most, for the app's map and its
spoken heads-up around dawn, dusk and night.

Sources:
  * where animals were hit: the state's own crash records, or its records of animals found dead on the road, with a location.
    SOURCES has one entry per state (19 of them), and the fetch functions say what each source is and leaves out.
  * FHWA HPMS: the state's roads with their daily traffic, read by build_hotspots.py. Local streets have no real traffic
    counts, so they are never listed. For Colorado, Oregon and Washington only the state's numbered highways count, since their
    sources cover no others.
Records that name neither the road nor its class go to the nearest road within NEAR_ANY_M. Tried on Virginia, whose records have
both: without them, 1,675 of its 1,700 listed miles are still listed.

How a stretch is picked:
  1. Roads are cut into pieces of about 2 miles: a numbered route by county, any other road by its own route id.
  2. Each animal crash goes to the road it happened on, as in build_hotspots.py.
  3. A piece is listed when it has at least MIN_CRASHES, at least FLAG_X times the state's average animal crashes per mile
     driven, and at least FLAG_X times the average per mile of road. The first alone would list quiet roads where hardly anything
     happens, the second alone would list every busy road. PRIOR pulls pieces with little evidence toward the average.
  4. Listed pieces that follow each other on one road become one stretch.
  5. A stretch is marked "worst" at WORST_X times both averages. In Virginia's quiet months (February to April, July to September)
     a month has 0.56 times the animal crashes of an average month, so these are the ones that are still at about twice the
     year's average then. The app speaks only on them in those months.
Peak and quiet months are told state by state, see seasons(): Florida's peak runs into the winter, Wyoming's starts in June.
Crash records hold only the crashes the police wrote up, a small part of the deer that are hit. So the file says where it
happens more than elsewhere, and a road that isn't in it is not safe. The app must not say so either.

File: "deer 2 <built> <first year>-<last year> <stretches> <12 letters, a month each: P peak, N normal, Q quiet> <deer or moose>", then a line per stretch, name TAB "worst" or nothing TAB encoded
polylines (5 decimals) joined by ";", then "end".

Usage: build_deer.py --states virginia --out out/ [--work work/]
       build_deer.py --states virginia --check 2023    (picks from the years before 2023, counts the crashes since then)
Needs numpy and shapely.
"""
import argparse
import collections
import csv
import datetime
import gzip
import hashlib
import io
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_hotspots as roads  # noqa: E402

PIECE_MI = 2.0
FLAG_X = 2.0
WORST_X = 3.5
PRIOR = 2.0
MIN_CRASHES = 4
PEAK_X = 1.15
QUIET_X = 0.7
PAGE = 2000

VDOT = "https://services.arcgis.com/p5v98VHDX9Atv3l7/ArcGIS/rest/services/Full_Crash/FeatureServer/0/query"
VDOT_CLASS = {"INT": 1, "OFE": 2, "OPA": 3, "MIA": 4, "MAC": 5, "MIC": 6, "LOC": 7}

# Crashes with deer in 23 states, collected from the states for a study (Cunningham 2022, doi 10.6084/m9.figshare.21112903).
# Each state's years end between 2017 and 2021, and the record names neither the road nor its class. Oregon's are to the nearest
# minute of latitude only, over a mile, so it has its own source.
STUDY = "https://ndownloader.figshare.com/files/37456654"
STUDY_MD5 = "a1cc52d009c8b258cb51c89e28bf0be7"
# Washington: state highways by the mile, with the deer and elk found dead and the crashes with them, 2019-2023.
WSDOT = "https://services.arcgis.com/rcya3vExsaVBGUDp/ArcGIS/rest/services/Full_Highway_Safety_Score/FeatureServer/0/query"
WSDOT_YEARS = (2019, 2023)
WSDOT_COUNTS = ("DeerCount", "ElkCount", "MooseCount", "DeerCrashCount", "ElkCrashCount")
# Minnesota: crashes with deer 2006-2022, collected from MnDOT for a University of Minnesota study.
MNDOT = ("https://services.arcgis.com/8df8p0NlLFEShl0r/arcgis/rest/services/Deer_Vehicle_Collision_Concentration_in_Minnesota_WFL1/"
         "FeatureServer/354/query")
TENNESSEE = "https://tnmap.tn.gov/arcgis/rest/services/SAFETY/DeerCrashes2019to2023/MapServer"
TENNESSEE_FROM = 2022  # before it, the map has only the crashes with someone hurt
PENNDOT = "https://gis.penndot.pa.gov/gishub/crashZip/Statewide/Statewide_{y}.zip"
# Colorado: large animals its crews found dead on state highways.
CDOT = "https://dtdapps.codot.gov/server/rest/services/Webapps/Environmental/MapServer/1/query"
# Oregon: animals hit on state highways, 2015-2019, from ODOT.
ODOT = "https://services.arcgis.com/uUvqNMGPm7axC2dD/arcgis/rest/services/WildlifeCollisions_Statewide_2015_2019/FeatureServer/0/query"
YEARS = 10  # a source's newest years that are used

# year, month: when it happened, None if the source doesn't say. crash: what build_hotspots.assign needs to find its road.
Hit = collections.namedtuple("Hit", "year month crash")
# sections: the roads the source covers. dates: [(year, month)] to tell the seasons by. years: first and last.
Source = collections.namedtuple("Source", "hits sections dates years")


def hit(year, month, lat, lon, cls=roads.ANY_CLASS, numbers=()):
    return Hit(year, month, roads.Crash(lat, lon, False, False, False, cls, set(numbers), ""))


def source(hits, sections, dates=None):
    """The source's newest YEARS years. [dates] when they should come from more than the crashes with a location."""
    last = max(h.year for h in hits)
    hits = [h for h in hits if h.year > last - YEARS]
    return Source(hits, sections, dates or [(h.year, h.month) for h in hits], (min(h.year for h in hits), last))


def layer(url, where, least, **q):
    """All rows of a map layer, as features. Throws when there are fewer than [least]: its fields or codes may have changed."""
    def ask(**more):
        d = json.loads(roads.fetch(url + "?" + urllib.parse.urlencode({"where": where, "f": "json", **more})))
        if "error" in d:
            raise IOError(f"{url}: {d['error']}")
        return d
    count = ask(returnCountOnly="true")["count"]
    if count < least:
        raise ValueError(f"only {count} rows in {url}; the layer may have changed")
    rows = []
    while len(rows) < count:
        got = ask(**{"returnGeometry": "false", "orderByFields": "OBJECTID", **q}, resultOffset=len(rows), resultRecordCount=PAGE)["features"]
        if not got:
            raise IOError(f"got {len(rows)} of {count} rows of {url}")
        rows += got
    return rows


def utc(ms):
    return datetime.datetime.fromtimestamp(ms / 1000, datetime.timezone.utc)


def vdot_hits(rows):
    """Animal crashes from VDOT rows. COLLISION_TYPE holds codes: 10 is a deer, 11 another animal."""
    out = []
    for r in rows:
        lat, lon = r.get("LAT"), r.get("LON")
        if not lat or not lon or not 36 < lat < 40 or not -84 < lon < -75:
            continue
        route = re.search(r"(?:IS|US|SR)0*(\d+)", r.get("RTE_NM") or "")
        t = utc(r["CRASH_DT"])
        out.append(hit(t.year, t.month, lat, lon, VDOT_CLASS.get(r.get("FUN")), [int(route[1])] if route else []))
    return out


def virginia(work, sections):
    rows = layer(VDOT, "COLLISION_TYPE IN ('10','11')", 50000, outFields="CRASH_DT,LAT,LON,RTE_NM,FUN")
    return source(vdot_hits([r["attributes"] for r in rows]), sections)


def study(work, state):
    """(crashes with a location, dates of all crashes) of one state in the 23-state study."""
    path = os.path.join(work, "deer-study.csv")
    if not os.path.exists(path):
        data = roads.fetch(STUDY)
        if hashlib.md5(data).hexdigest() != STUDY_MD5:
            raise IOError("the study's file is not the one this was written for")
        with open(path, "wb") as f:
            f.write(data)
    with open(path, encoding="latin-1", newline="") as f:
        return study_hits([r for r in csv.DictReader(f) if r["state"] == state])


def study_hits(rows):
    hits, dates = [], []
    for r in rows:
        if r["date_time"] in ("", "NA"):
            continue
        when = int(r["date_time"][:4]), int(r["date_time"][5:7])
        dates.append(when)
        try:
            lat, lon = float(r["Latitude"]), -abs(float(r["Longitude"]))  # Florida's have no minus sign
            near = abs(lat - float(r["lat_CountyCentroid"])) < 3 and abs(lon - float(r["long_CountyCentroid"])) < 6
        except ValueError:  # NA
            continue
        if near:  # a few are mistyped, nowhere near the county they say
            hits.append(hit(*when, lat, lon))
    return hits, dates


def from_study(state):
    def fetch(work, sections):
        hits, dates = study(work, state)
        s = source(hits, sections)
        return s._replace(dates=[d for d in dates if s.years[0] <= d[0] <= s.years[1]])
    return fetch


def mndot_hits(rows):
    out = []
    for r in rows:
        if not r["latitude"] or not r["longitude"] or not 43 < r["latitude"] < 50 or not -98 < r["longitude"] < -89:
            continue
        # "USTH 12", "MNTH 210", "ISTH 35E SB", "I-35". A county road's number could be a highway's too, so it's left out.
        route = re.match(r"(?:USTH|MNTH|ISTH|TH|US|MN|I)[ -]*0*(\d+)", r["Roadway_Name"] or "")
        t = utc(r["date_time_of_incident"])
        out.append(hit(t.year, t.month, r["latitude"], r["longitude"], numbers=[int(route[1])] if route else []))
    return out


def minnesota(work, sections):
    rows = layer(MNDOT, "1=1", 30000, outFields="date_time_of_incident,Roadway_Name,latitude,longitude", orderByFields="OBJECTID_1")
    return source(mndot_hits([r["attributes"] for r in rows]), sections)


def tennessee(work, sections):
    info = json.loads(roads.fetch(TENNESSEE + "?f=json"))
    hits = {}  # by record number, in case a crash is on two layers
    for l in info["layers"]:
        if re.search(r"(?:Fatal|Injury|Property Damage) Crash", l["name"]):
            for r in layer(f"{TENNESSEE}/{l['id']}/query", "1=1", 1, outFields="MstrRecNbrTxt,CrashDate,LatDecimalNmb,LongDecimalNmb"):
                r = r["attributes"]
                t, lat, lon = utc(r["CrashDate"]), r["LatDecimalNmb"], r["LongDecimalNmb"]
                if t.year >= TENNESSEE_FROM and lat and lon and 34.5 < lat < 37 and -91 < lon < -81:
                    hits[r["MstrRecNbrTxt"]] = hit(t.year, t.month, lat, lon)
    if len(hits) < 20000:
        raise ValueError(f"only {len(hits)} crashes in Tennessee; the map may have changed")
    return source(list(hits.values()), sections)


def penndot_hits(crashes, flags, roadways):
    """PennDOT's tables of one year, as csv rows. State roads up to 999 carry their route number; above it's a local state road."""
    deer = {r["CRN"] for r in flags if r["DEER_RELATED"] == "1"}
    numbers = collections.defaultdict(set)
    for r in roadways:
        if r["CRN"] in deer and (n := roads.num(r["ROUTE"])) and n < 1000:
            numbers[r["CRN"]].add(n)
    out = []
    for r in crashes:
        if r["CRN"] not in deer:
            continue
        try:
            lat, lon = float(r["DEC_LATITUDE"]), float(r["DEC_LONGITUDE"])
        except ValueError:
            continue
        if 39 < lat < 43 and -81 < lon < -74:
            out.append(hit(int(r["CRASH_YEAR"]), int(r["CRASH_MONTH"]), lat, lon, numbers=numbers[r["CRN"]]))
    return out


def pennsylvania(work, sections):
    hits, got, y = [], 0, datetime.date.today().year
    while got < YEARS and y > datetime.date.today().year - YEARS - 4:
        path = os.path.join(work, f"penndot{y}.zip")
        try:
            if not os.path.exists(path):
                data = roads.fetch(PENNDOT.format(y=y))
                with open(path, "wb") as f:
                    f.write(data)
            with zipfile.ZipFile(path) as z:
                def table(name):
                    found = next(n for n in z.namelist() if os.path.basename(n).upper().startswith(name))
                    return csv.DictReader(io.TextIOWrapper(z.open(found), "latin-1", newline=""))
                hits += penndot_hits(table("CRASH"), table("FLAG"), table("ROADWAY"))
            got += 1
        except urllib.error.HTTPError as e:
            roads.log(f"PennDOT {y}: {e.code}")
        y -= 1
    if got < YEARS or len(hits) < 30000:
        raise ValueError(f"only {len(hits)} crashes from {got} years in Pennsylvania")
    return source(hits, sections)


def signed(sections, numbers=None):
    """Only the numbered routes (those in [numbers]), for a source that covers only the state's own highways."""
    return [s for s in sections if s.number and (numbers is None or s.number in numbers)]


def oregon(work, sections):
    hits = []
    for r in layer(ODOT, "ANIMAL IN ('Deer','Elk','Antelope')", 30000, outFields="DATE,LAT,LONGTD"):  # its highway numbers aren't the route numbers on the signs
        t, lat, lon = utc(r["attributes"]["DATE"]), r["attributes"]["LAT"], r["attributes"]["LONGTD"]
        if lat and lon and 41.9 < lat < 46.4 and -125 < lon < -116:
            hits.append(hit(t.year, t.month, lat, lon))
    return source(hits, signed(sections))


def colorado(work, sections):
    rows = layer(CDOT, "Species IN ('DEER','ELK','PRONGHORN','MOOSE','SHEEP') AND Year_ > 0", 40000, outFields="Year_,Month_,Hwy", returnGeometry="true", outSR="4326")
    hits = []
    for r in rows:
        a, g = r["attributes"], r.get("geometry") or {}
        route = re.match(r"0*(\d+)", a["Hwy"] or "")  # "025A"
        if route and a["Month_"] and isinstance(g.get("y"), float) and 36.9 < g["y"] < 41.1 and -109.2 < g["x"] < -102:
            hits.append(hit(int(a["Year_"]), int(a["Month_"]), g["y"], g["x"], numbers=[int(route[1])]))
    return source(hits, signed(sections, {n for h in hits for n in h.crash.numbers}))


def wsdot_hits(rows, sections):
    """A hit for every animal counted on a mile, put in the middle of the longest road section inside the mile's outline."""
    from shapely import LineString, STRtree, polygons
    lines = [(LineString(part), s.number) for s in sections for part in s.line]
    tree = STRtree([l for l, _ in lines])
    out = []
    for r in rows:
        a = r["attributes"]
        n = sum(a[c] or 0 for c in WSDOT_COUNTS)
        route = re.match(r"0*(\d+)", a["RouteID"] or "")  # "002", "101COABERDN"
        if not n or not route or not r.get("geometry"):
            continue
        outline = polygons(r["geometry"]["rings"][0]).buffer(0)
        inside = [lines[i][0].intersection(outline) for i in tree.query(outline, predicate="intersects") if lines[i][1] == int(route[1])]
        inside = [p for g in inside for p in getattr(g, "geoms", [g]) if p.geom_type == "LineString"]
        if inside:
            p = max(inside, key=lambda g: g.length).interpolate(0.5, normalized=True)
            out += [hit(WSDOT_YEARS[1], None, p.y, p.x, numbers=[int(route[1])])] * n
    return out


def washington(work, sections):
    rows = layer(WSDOT, "1=1", 6000, outFields=",".join(("RouteID",) + WSDOT_COUNTS), returnGeometry="true", outSR="4326")
    sections = signed(sections, {int(m[1]) for r in rows if (m := re.match(r"0*(\d+)", r["attributes"]["RouteID"] or ""))})
    return Source(wsdot_hits(rows, sections), sections, study(work, "Washington")[1], WSDOT_YEARS)


# State slug: its FIPS code and where its animal crashes come from.
SOURCES = {
    "alaska": (2, from_study("Alaska")), "colorado": (8, colorado), "connecticut": (9, from_study("Connecticut")),
    "florida": (12, from_study("Florida")), "georgia": (13, from_study("Georgia")), "idaho": (16, from_study("Idaho")),
    "iowa": (19, from_study("Iowa")), "kansas": (20, from_study("Kansas")), "maryland": (24, from_study("Maryland")),
    "massachusetts": (25, from_study("Massachusetts")), "minnesota": (27, minnesota), "oregon": (41, oregon),
    "pennsylvania": (42, pennsylvania), "south-carolina": (45, from_study("South Carolina")), "tennessee": (47, tennessee),
    "texas": (48, from_study("Texas")), "virginia": (51, virginia), "washington": (53, washington), "wyoming": (56, from_study("Wyoming")),
}
ANIMAL = {"alaska": "moose"}  # what nearly all of them are, where that's not deer


def seasons(dates):
    """A letter per month, January first: P when at least PEAK_X times an average month's crashes happen, Q (quiet) below QUIET_X, else N.
    Only from years that are all there. A month between two peak months is one too."""
    by_year = collections.defaultdict(collections.Counter)
    for y, m in dates:
        by_year[y][m] += 1
    most = max(c.total() for c in by_year.values())
    whole = [c for c in by_year.values() if len(c) == 12 and c.total() >= most / 2]
    if not whole:
        raise ValueError("no whole year to tell the seasons by")
    n = [sum(c[m] for c in whole) for m in range(1, 13)]
    x = [12 * v / sum(n) for v in n]
    peak = [v >= PEAK_X for v in x]
    return "".join("P" if peak[i] or peak[i - 1] and peak[(i + 1) % 12] else "Q" if x[i] < QUIET_X else "N" for i in range(12)), x


def pieces(sections):
    """[(road, section indexes in driving order)], about PIECE_MI each; a road's pieces follow each other."""
    groups = collections.defaultdict(list)
    for i, s in enumerate(sections):
        groups[(s.kind, s.number, s.county) if s.kind and s.county else (s.route,)].append(i)
    out = []
    for key, idx in groups.items():
        total = sum(sections[i].miles for i in idx)
        n = max(1, round(total / PIECE_MI))
        if len(key) == 1:
            order = sorted(idx, key=lambda i: sections[i].begin)
        else:  # several route ids, each with its own mile points: along the way the road runs instead
            order = [i for _, i in sorted(zip(roads.along_axis([sections[i].line[0][0] for i in idx]), idx))] if n > 1 else idx
        cur, done, k = [], 0.0, 1
        for i in order:
            cur.append(i)
            done += sections[i].miles
            if done >= total * k / n and k < n:
                out.append((key, cur))
                cur, k = [], k + 1
        if cur:
            out.append((key, cur))
    return out


def pick(postal, hits, sections):
    """The listed stretches as (name, whether it's one of the worst, sections), and which section each hit is on."""
    where = roads.assign([h.crash for h in hits], sections)
    n = collections.Counter(i for i in where if i is not None)
    crashes = sum(n.values())
    per_mile = crashes / sum(s.miles for s in sections)
    per_driven = crashes / sum(s.miles * s.daily for s in sections)

    def times(idx):
        """How many times the state's average, by road and by driving, whichever is less."""
        mine = sum(n[i] for i in idx)
        by_mile = (mine + PRIOR) / (per_mile * sum(sections[i].miles for i in idx) + PRIOR)
        by_driven = (mine + PRIOR) / (per_driven * sum(sections[i].miles * sections[i].daily for i in idx) + PRIOR)
        return min(by_mile, by_driven)

    found, before = [], None
    for key, idx in pieces(sections):
        if sum(n[i] for i in idx) >= MIN_CRASHES and times(idx) >= FLAG_X:
            if before == key:
                found[-1] += idx
            else:
                found.append(list(idx))
            before = key
        else:
            before = None
    return [(tidy(roads.road_name(postal, sections, idx, [])), times(idx) >= WORST_X, idx) for idx in found], where


def tidy(name):
    """Without what only a map index needs: "Sunnydale Road, N", "Hollywood Road (wasilla)"."""
    return re.sub(r"\s*(?:\([^)]*\)?|,\s*[NSEW]{1,2})$", "", name)


def text(stretches, sections, built, years, season, animal):
    lines = [f"{name}\t{'worst' if worst else ''}\t{';'.join(roads.join_lines([p for i in idx for p in sections[i].line]))}" for name, worst, idx in stretches]
    return "\n".join([f"deer 2 {built} {years[0]}-{years[1]} {len(lines)} {season} {animal}", *lines, "end", ""])


def check(postal, hits, sections, year):
    """How well the stretches picked from the years before [year] hold the crashes since."""
    found, _ = pick(postal, [h for h in hits if h.year < year], sections)
    later = [i for i in roads.assign([h.crash for h in hits if h.year >= year], sections) if i is not None]
    listed = {i for _, _, idx in found for i in idx}
    share = sum(i in listed for i in later) / len(later)
    miles = sum(sections[i].miles for i in listed) / sum(s.miles for s in sections)
    driven = sum(sections[i].miles * sections[i].daily for i in listed) / sum(s.miles * s.daily for s in sections)
    print(f"Picked before {year}: {100 * miles:.1f}% of miles, {100 * driven:.1f}% of driving; {100 * share:.1f}% of {len(later)} later crashes, "
          f"{share / driven:.1f} times the average per mile driven")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--states", default="all", help="all, or slugs separated by commas")
    p.add_argument("--out", default="out")
    p.add_argument("--work", default="work")
    p.add_argument("--check", type=int, metavar="YEAR")
    args = p.parse_args()
    want = list(SOURCES) if args.states == "all" else [s.strip() for s in args.states.split(",") if s.strip()]
    os.makedirs(args.out, exist_ok=True)
    os.makedirs(args.work, exist_ok=True)
    failed = []
    for slug in want:
        try:
            build(slug, args)
        except Exception as e:
            if args.states != "all":
                raise
            print(f"::warning::{slug}: FAILED, keeping what's published ({type(e).__name__}: {e})", flush=True)
            failed.append(slug)
    if failed:
        sys.exit(1 if len(failed) == len(want) else 0)


def build(slug, args):
    code, fetch = SOURCES[slug]
    postal = roads.FIPS[code][1]
    hits, sections, dates, years = fetch(args.work, roads.parse_sections(roads.fetch_sections(code, args.work)))
    if not sections:
        raise ValueError("no road sections")
    if args.check:
        return check(postal, hits, sections, args.check)
    season, by_month = seasons(dates)
    found, where = pick(postal, hits, sections)
    path = os.path.join(args.out, f"deer-{slug}.txt.gz")
    with open(path, "wb") as f:
        f.write(gzip.compress(text(found, sections, datetime.date.today().isoformat(), years, season, ANIMAL.get(slug, "deer")).encode(), 9, mtime=0))
    listed = {i for _, _, idx in found for i in idx}
    miles, total = sum(sections[i].miles for i in listed), sum(s.miles for s in sections)
    placed = [i for i in where if i is not None]
    print(f"{slug}: {years[0]}-{years[1]}, {len(placed)} of {len(hits)} animals placed; {len(found)} stretches ({sum(w for _, w, _ in found)} worst), "
          f"{miles:,.0f} of {total:,.0f} miles ({100 * miles / total:.1f}%) with {100 * sum(i in listed for i in placed) / len(placed):.0f}% of them; "
          f"{season} {' '.join(f'{v:.2f}' for v in by_month)}; {os.path.getsize(path) >> 10} KB", flush=True)


if __name__ == "__main__":
    main()
