#!/usr/bin/env python3
"""Builds crash_hotspots.json, the list of crash hotspots in each state map pack.

Sources (both free and public):
  * NHTSA FARS: every fatal crash in the US, with its location. Used for every state.
    https://static.nhtsa.gov/nhtsa/downloads/FARS/<year>/National/FARS<year>NationalCSV.zip
  * VDOT crash data (Virginia Roads "Full_Crash" ArcGIS layer): every police-reported crash in
    Virginia, all severities. Used for Virginia instead of FARS (it already holds the fatal ones).
    If VDOT can't be reached, Virginia falls back to FARS.

How a hotspot is picked (kept simple on purpose; no traffic counts yet):
  1. Crashes from the last 5 years are dropped into a grid of ~330 m squares.
  2. Each square is scored with its 8 neighbours (so a ~1 km area), fatal and serious-injury
     crashes counting 3, others 1. The best area is taken first, its squares are used up, and so on.
  3. An area is a hotspot if it holds at least 5 crashes (3 when a state only has fatal crashes,
     since those are rare). Where all severities are known, only the top 5% of areas are kept.
Each hotspot lists its centre, radius, crash counts (fatal, serious, wet road, snow or ice,
dark) and the road most of its crashes were on, so the app can say something useful.

Usage:
  build_hotspots.py --states virginia,maryland --out out/  [--work work/] [--states-file states.json]
  build_hotspots.py --states all --out out/
  build_hotspots.py --fars-csv accident.csv ...   (local test: use these instead of downloading)
Writes out/<slug>.json for each state. Python standard library only.
"""
import argparse
import collections
import csv
import io
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

YEARS = 5
CELL_DEG = 0.003            # grid square height in degrees of latitude (~330 m)
MIN_CRASHES_ALL = 5         # where all severities are known
MIN_CRASHES_FATAL_ONLY = 3  # where only fatal crashes are known (FARS)
TOP_FRACTION = 0.05
MAX_HOTSPOTS = 2000         # keeps a state's file small (~200 KB)
UA = "TruckAlertsMaps/1.0 (crash hotspot builder; github.com/WheelMonk/truck-alerts-maps)"

FARS_URL = "https://static.nhtsa.gov/nhtsa/downloads/FARS/{y}/National/FARS{y}NationalCSV.zip"
VDOT_URL = "https://services.arcgis.com/p5v98VHDX9Atv3l7/ArcGIS/rest/services/Full_Crash/FeatureServer/0/query"
VDOT_FIELDS = ["OBJECTID", "CRASH_YEAR", "LAT", "LON", "CRASH_SEVERITY", "WEATHER_CONDITION",
               "ROADWAY_SURFACE_COND", "LIGHT_CONDITION", "RTE_NM", "ROUTE_OR_STREET_NM"]

# FIPS state codes used by FARS, by state name as in states.json.
FIPS = {
    1: "Alabama", 2: "Alaska", 4: "Arizona", 5: "Arkansas", 6: "California", 8: "Colorado", 9: "Connecticut",
    10: "Delaware", 11: "District of Columbia", 12: "Florida", 13: "Georgia", 15: "Hawaii", 16: "Idaho",
    17: "Illinois", 18: "Indiana", 19: "Iowa", 20: "Kansas", 21: "Kentucky", 22: "Louisiana", 23: "Maine",
    24: "Maryland", 25: "Massachusetts", 26: "Michigan", 27: "Minnesota", 28: "Mississippi", 29: "Missouri",
    30: "Montana", 31: "Nebraska", 32: "Nevada", 33: "New Hampshire", 34: "New Jersey", 35: "New Mexico",
    36: "New York", 37: "North Carolina", 38: "North Dakota", 39: "Ohio", 40: "Oklahoma", 41: "Oregon",
    42: "Pennsylvania", 44: "Rhode Island", 45: "South Carolina", 46: "South Dakota", 47: "Tennessee",
    48: "Texas", 49: "Utah", 50: "Vermont", 51: "Virginia", 53: "Washington", 54: "West Virginia",
    55: "Wisconsin", 56: "Wyoming",
}

# FARS codes (FARS Analytical User's Manual). WEATHER: 2 rain; 3 sleet/hail, 4 snow,
# 11 blowing snow, 12 freezing rain. LGT_COND: 2 dark not lighted, 3 dark lighted, 6 dark unknown.
FARS_WET, FARS_ICE, FARS_DARK = {2}, {3, 4, 11, 12}, {2, 3, 6}
# VDOT (Virginia FR300 police report) codes. Surface: 1 dry, 2 wet, 3 snowy, 4 icy, 9 standing/moving
# water, 10 slush. Weather: 1 no adverse, 3 fog, 4 mist, 5 rain, 6 snow, 7 sleet/hail.
# Light: 1 dawn, 2 daylight, 3 dusk, 4-6 darkness. (Checked against the counts in a full 2021-2025 pull.)
VDOT_WET_SURF, VDOT_ICE_SURF = {2, 9}, {3, 4, 10}
VDOT_WET_WX, VDOT_ICE_WX = {4, 5}, {6, 7}
VDOT_DARK = {4, 5, 6}

Crash = collections.namedtuple("Crash", "lat lon severe fatal wet ice dark road")


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def fetch(url, tries=6):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=300) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code in (403, 404):  # not published (yet)
                raise
            err = e
        except Exception as e:  # network drops: try again
            err = e
        log(f"  retry {i + 1} for {url}: {err}")
        time.sleep(min(60, 10 * (i + 1)))
    raise IOError(f"couldn't download {url}: {err}")


def code(v):
    """Leading number of a coded value ('2', '2. Wet', 2.0) or None."""
    m = re.match(r"\s*(\d+)", str(v if v is not None else ""))
    return int(m.group(1)) if m else None


# ---------- FARS ----------

def fars_years(work):
    """Downloads the newest YEARS years of FARS that exist. Returns {year: accident.csv text}."""
    got = {}
    y = time.gmtime().tm_year
    while len(got) < YEARS and y > time.gmtime().tm_year - YEARS - 4:
        path = os.path.join(work, f"fars{y}.zip")
        try:
            if not os.path.exists(path):
                data = fetch(FARS_URL.format(y=y))
                with open(path, "wb") as f:
                    f.write(data)
            with zipfile.ZipFile(path) as z:
                name = next(n for n in z.namelist() if re.search(r"(^|/)accident\.csv$", n, re.I))
                raw = z.read(name)
                got[y] = raw[3:].decode("latin-1") if raw.startswith(b"\xef\xbb\xbf") else raw.decode("latin-1")
            log(f"FARS {y}: ok")
        except urllib.error.HTTPError:
            log(f"FARS {y}: not released yet")
        y -= 1
    if len(got) < YEARS:
        raise IOError(f"only found FARS years {sorted(got)}")
    return got


def parse_fars(texts):
    """{state name: [Crash]} from accident.csv texts."""
    out = collections.defaultdict(list)
    skipped, per_file = 0, []
    for text in texts:
        before = sum(map(len, out.values()))
        for row in csv.DictReader(io.StringIO(text)):
            row = {re.sub(r"[^A-Z_]", "", k.upper()): v for k, v in row.items() if k}
            try:
                lat, lon = float(row["LATITUDE"]), float(row["LONGITUD"])
            except (KeyError, ValueError):
                skipped += 1
                continue
            if not (-90 < lat < 90 and -180 < lon < 180) or lat in (77.7777, 88.8888, 99.9999):
                skipped += 1
                continue
            state = FIPS.get(code(row.get("STATE")))
            if not state:
                continue
            wx, light = code(row.get("WEATHER")), code(row.get("LGT_COND"))
            out[state].append(Crash(lat, lon, True, True, wx in FARS_WET, wx in FARS_ICE,
                                    light in FARS_DARK, tidy_road(row.get("TWAY_ID", ""))))
        per_file.append(sum(map(len, out.values())) - before)
        log(f"  FARS file: {per_file[-1]} crashes")
    log(f"FARS: {sum(map(len, out.values()))} crashes with a location, {skipped} without")
    if texts and any(n == 0 for n in per_file):
        raise ValueError("a FARS file had no usable crashes; its columns may have changed")
    return out


# ---------- VDOT ----------

def fetch_vdot(work):
    """All Virginia crashes from the last YEARS full years, as a list of attribute dicts (cached)."""
    last = time.gmtime().tm_year - 1
    first = last - YEARS + 1
    cache = os.path.join(work, f"vdot-{first}-{last}.jsonl")
    if os.path.exists(cache):
        with open(cache) as f:
            return [json.loads(l) for l in f], (first, last)
    rows, after = [], -1
    with open(cache + ".tmp", "w") as f:
        while True:
            q = {
                "where": f"CRASH_YEAR >= '{first}' AND CRASH_YEAR <= '{last}' AND OBJECTID > {after}",
                "outFields": ",".join(VDOT_FIELDS), "returnGeometry": "false",
                "orderByFields": "OBJECTID", "resultRecordCount": "2000", "f": "json",
            }
            page = json.loads(fetch(VDOT_URL + "?" + urllib.parse.urlencode(q)))
            if "error" in page:
                raise IOError(f"VDOT: {page['error']}")
            feats = [ft["attributes"] for ft in page.get("features", [])]
            if not feats:
                break
            for a in feats:
                f.write(json.dumps(a) + "\n")
            rows += feats
            after = feats[-1]["OBJECTID"]
            if len(rows) % 50000 < len(feats):
                log(f"  VDOT: {len(rows)} crashes so far")
    os.replace(cache + ".tmp", cache)
    return rows, (first, last)


def parse_vdot(rows):
    out, skipped = [], 0
    seen = {k: collections.Counter() for k in ("CRASH_SEVERITY", "WEATHER_CONDITION", "ROADWAY_SURFACE_COND", "LIGHT_CONDITION", "RTE_NM")}
    for a in rows:
        for k in seen:
            seen[k][str(a.get(k))] += 1
        try:
            lat, lon = float(a["LAT"]), float(a["LON"])
        except (TypeError, ValueError, KeyError):
            skipped += 1
            continue
        if not (36 < lat < 40 and -84 < lon < -75):
            skipped += 1
            continue
        sev = str(a.get("CRASH_SEVERITY") or "").strip().upper()[:1]
        surf, wx, light = code(a.get("ROADWAY_SURFACE_COND")), code(a.get("WEATHER_CONDITION")), code(a.get("LIGHT_CONDITION"))
        out.append(Crash(lat, lon, sev in ("K", "A"), sev == "K",
                         surf in VDOT_WET_SURF or wx in VDOT_WET_WX, surf in VDOT_ICE_SURF or wx in VDOT_ICE_WX,
                         light in VDOT_DARK, tidy_road(a.get("RTE_NM") or a.get("ROUTE_OR_STREET_NM") or "")))
    log(f"VDOT: {len(out)} crashes with a location, {skipped} without")
    for k, c in seen.items():  # so the build log shows whether the codes look as expected
        log(f"  {k}: {dict(c.most_common(12))}")
    return out


# ---------- hotspots ----------

def tidy_road(name):
    """Short road label: 'I-95', 'US-29', 'SR-7', or the street name. VDOT route names look like
    'R-VA   IS00095NB' or 'R-VA   US00029SB'; FARS TWAY_ID like 'I-95' or 'SR-7'."""
    s = re.sub(r"\s+", " ", str(name or "")).strip()
    m = re.match(r"^R-VA\s*(IS|US|SR)0*(\d+)", s)
    if m:
        return {"IS": "I-", "US": "US-", "SR": "VA-"}[m.group(1)] + m.group(2)
    if re.match(r"^R-VA", s):
        return ""  # secondary/local route ids aren't useful aloud
    return s[:40]


def hotspots(crashes, all_severities):
    if not crashes:
        return []
    lat0 = sum(c.lat for c in crashes) / len(crashes)
    dlon = CELL_DEG / max(0.2, math.cos(math.radians(lat0)))
    cells = collections.defaultdict(list)
    for c in crashes:
        cells[(math.floor(c.lat / CELL_DEG), math.floor(c.lon / dlon))].append(c)
    weight = {k: sum(3 if c.severe else 1 for c in v) for k, v in cells.items()}

    def around(k):
        return [(k[0] + i, k[1] + j) for i in (-1, 0, 1) for j in (-1, 0, 1)]

    score = {k: sum(weight.get(n, 0) for n in around(k)) for k in cells}
    min_n = MIN_CRASHES_ALL if all_severities else MIN_CRASHES_FATAL_ONLY
    used, found = set(), []
    for k in sorted(score, key=score.get, reverse=True):
        if k in used:
            continue
        group = [n for n in around(k) if n in cells and n not in used]
        members = [c for n in group for c in cells[n]]
        if len(members) < min_n:
            continue
        used.update(around(k))
        found.append((sum(3 if c.severe else 1 for c in members), members))
    found.sort(key=lambda t: t[0], reverse=True)
    if all_severities:
        found = found[:max(1, round(len(found) * TOP_FRACTION))]
    return [describe(m) for _, m in found[:MAX_HOTSPOTS]]


def describe(members):
    lat = sum(c.lat for c in members) / len(members)
    lon = sum(c.lon for c in members) / len(members)
    kx = 111320 * math.cos(math.radians(lat))
    d = sorted(math.hypot((c.lat - lat) * 110540, (c.lon - lon) * kx) for c in members)
    radius = d[min(len(d) - 1, int(len(d) * 0.9))]
    roads = collections.Counter(c.road for c in members if c.road)
    return {
        "lat": round(lat, 5), "lon": round(lon, 5), "r": int(min(600, max(150, radius + 50))),
        "n": len(members), "k": sum(c.fatal for c in members), "a": sum(c.severe and not c.fatal for c in members),
        "wet": sum(c.wet for c in members), "ice": sum(c.ice for c in members), "dark": sum(c.dark for c in members),
        "road": roads.most_common(1)[0][0] if roads else "",
    }


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--states", default="all", help="all, or slugs separated by commas")
    p.add_argument("--states-file", default=os.path.join(os.path.dirname(__file__), "..", "states.json"))
    p.add_argument("--out", required=True)
    p.add_argument("--work", default="work")
    p.add_argument("--fars-csv", nargs="*", help="local accident.csv files (tests); skips downloads")
    p.add_argument("--vdot-jsonl", help="local VDOT rows (tests); skips the download")
    args = p.parse_args()

    with open(args.states_file) as f:
        states = json.load(f)["states"]
    want = None if args.states.strip() == "all" else {s.strip() for s in args.states.split(",") if s.strip()}
    states = [s for s in states if want is None or s["slug"] in want]
    if not states:
        sys.exit(f"No states matched {args.states!r}")
    os.makedirs(args.out, exist_ok=True)
    os.makedirs(args.work, exist_ok=True)

    if args.fars_csv is not None:
        texts = {}
        for path in args.fars_csv:
            with open(path, encoding="latin-1") as f:
                texts[len(texts)] = f.read()
        years = None
    else:
        texts = fars_years(args.work)
        years = (min(texts), max(texts))
    fars = parse_fars(texts.values())
    fars_src = {"name": "NHTSA Fatality Analysis Reporting System (FARS)", "years": years,
                "severities": "fatal", "url": "https://www.nhtsa.gov/research-data/fatality-analysis-reporting-system-fars"}

    vdot = None
    if any(s["slug"] == "virginia" for s in states):
        try:
            if args.vdot_jsonl:
                with open(args.vdot_jsonl) as f:
                    rows, vyears = [json.loads(l) for l in f], None
            else:
                rows, vyears = fetch_vdot(args.work)
            vdot = (parse_vdot(rows), vyears)
            if len(vdot[0]) < 1000 and not args.vdot_jsonl:
                log("VDOT returned too few crashes; using FARS for Virginia")
                vdot = None
        except Exception as e:
            log(f"VDOT unavailable ({e}); using FARS for Virginia")

    built = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    for s in states:
        if s["slug"] == "virginia" and vdot:
            crashes, all_sev = vdot[0], True
            source = {"name": "Virginia Department of Transportation crash data", "years": vdot[1],
                      "severities": "all", "url": "https://www.virginiaroads.org"}
        else:
            crashes, all_sev, source = fars.get(s["name"], []), False, fars_src
        spots = hotspots(crashes, all_sev)
        doc = {
            "format": 1, "region": s["slug"], "name": s["name"], "built": built,
            "years": YEARS, "source": source,
            "rule": (f"~1 km areas with at least {MIN_CRASHES_ALL} crashes in {YEARS} years, top {int(TOP_FRACTION * 100)}% "
                     "by crashes (fatal and serious-injury crashes count 3)" if all_sev else
                     f"~1 km areas with at least {MIN_CRASHES_FATAL_ONLY} fatal crashes in {YEARS} years"),
            "fields": {"lat": "centre", "lon": "centre", "r": "radius in metres", "n": "crashes",
                       "k": "fatal crashes", "a": "serious-injury crashes", "wet": "on wet roads or in rain",
                       "ice": "in snow or ice", "dark": "after dark", "road": "road most were on"},
            "hotspots": spots,
        }
        path = os.path.join(args.out, f"{s['slug']}.json")
        with open(path, "w") as f:
            json.dump(doc, f, separators=(",", ":"))
        log(f"{s['name']}: {len(crashes)} crashes -> {len(spots)} hotspots ({os.path.getsize(path) >> 10} KB)")


if __name__ == "__main__":
    main()
