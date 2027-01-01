#!/usr/bin/env python3
"""Builds crash_hotspots.json: the roads in each state that are at least twice as dangerous as the
national average, for the app's crash hotspot alerts.

Sources (both free and public domain):
  * NHTSA FARS: every fatal crash in the US, with its location.
    https://static.nhtsa.gov/nhtsa/downloads/FARS/<year>/National/FARS<year>NationalCSV.zip
  * FHWA HPMS ("HPMS Spatial All Sections"): the country's roads with their daily traffic.
    https://data.transportation.gov/d/42um-tgh5

How a road is rated:
  1. Roads (interstates down to minor collectors; local streets have no real traffic counts) are cut
     into stretches of about 10 miles: a numbered route by county, any other road by its own route id.
     Quiet roads get longer ones, up to a whole county, so there's enough driving to judge them by.
  2. Each fatal crash of the last 5 years goes to the road it happened on: the nearest one, preferring
     the route number, then the road class, on the crash record.
  3. A stretch's expected crashes are its miles driven times the national rate, which is worked out from
     the same two sources and the same road classes.
  4. The stretch is listed when (crashes + PRIOR) / (expected + PRIOR) is at least 2, with at least
     MIN_CRASHES. PRIOR pulls stretches with little evidence toward the average, so one or two crashes
     on a quiet road never make it "dangerous".
The file holds the road's name and line only, no counts or rates: the app doesn't show any.

Usage:
  build_hotspots.py --states virginia,maryland --out out/  [--work work/] [--report report.csv]
  build_hotspots.py --states all --out out/
  build_hotspots.py --national-miles          (new HPMS year: recomputes NATIONAL_DAILY_MILES)
Writes out/<slug>.json for each state. Needs numpy and shapely.
"""
import argparse
import collections
import concurrent.futures
import csv
import gzip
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
FLAG_X = 2.0        # listed at this many times the national rate
PRIOR = 2.0         # weight of the national average, in crashes
MIN_CRASHES = 4
STRETCH_MI = 10.0
STRETCH_EXPECTED = 1.5  # quiet roads get longer stretches, until about this many crashes would be average
NEAR_M = 60         # a crash this close to a road can belong to it
NEAR_SAME_M = 200   # ... or this close when the crash record names that route
ANY_CLASS = 0       # road class of a crash whose record has none (build_deer.py): it belongs to a road within NEAR_ANY_M
NEAR_ANY_M = 45
UA = "TruckAlertsMaps/1.0 (crash hotspot builder; github.com/WheelMonk/truck-alerts-maps)"

FARS_URL = "https://static.nhtsa.gov/nhtsa/downloads/FARS/{y}/National/FARS{y}NationalCSV.zip"
# HPMS gets a new dataset id each year. When changing it, run --national-miles and update the figure.
HPMS_YEAR = 2024
HPMS_URL = "https://data.transportation.gov/resource/42um-tgh5.json"
HPMS_WHERE = "aadt > 0 AND f_system <= 6 AND facility_type in (1, 2)"  # no ramps, no local streets
NATIONAL_DAILY_MILES = 7_758_748_373  # on those road classes, all states (2.83 trillion a year)
PAGE = 30000

# FIPS state codes, by state name as in states.json, and postal codes for route names.
FIPS = {
    1: ("Alabama", "AL"), 2: ("Alaska", "AK"), 4: ("Arizona", "AZ"), 5: ("Arkansas", "AR"), 6: ("California", "CA"),
    8: ("Colorado", "CO"), 9: ("Connecticut", "CT"), 10: ("Delaware", "DE"), 11: ("District of Columbia", "DC"),
    12: ("Florida", "FL"), 13: ("Georgia", "GA"), 15: ("Hawaii", "HI"), 16: ("Idaho", "ID"), 17: ("Illinois", "IL"),
    18: ("Indiana", "IN"), 19: ("Iowa", "IA"), 20: ("Kansas", "KS"), 21: ("Kentucky", "KY"), 22: ("Louisiana", "LA"),
    23: ("Maine", "ME"), 24: ("Maryland", "MD"), 25: ("Massachusetts", "MA"), 26: ("Michigan", "MI"),
    27: ("Minnesota", "MN"), 28: ("Mississippi", "MS"), 29: ("Missouri", "MO"), 30: ("Montana", "MT"),
    31: ("Nebraska", "NE"), 32: ("Nevada", "NV"), 33: ("New Hampshire", "NH"), 34: ("New Jersey", "NJ"),
    35: ("New Mexico", "NM"), 36: ("New York", "NY"), 37: ("North Carolina", "NC"), 38: ("North Dakota", "ND"),
    39: ("Ohio", "OH"), 40: ("Oklahoma", "OK"), 41: ("Oregon", "OR"), 42: ("Pennsylvania", "PA"),
    44: ("Rhode Island", "RI"), 45: ("South Carolina", "SC"), 46: ("South Dakota", "SD"), 47: ("Tennessee", "TN"),
    48: ("Texas", "TX"), 49: ("Utah", "UT"), 50: ("Vermont", "VT"), 51: ("Virginia", "VA"), 53: ("Washington", "WA"),
    54: ("West Virginia", "WV"), 55: ("Wisconsin", "WI"), 56: ("Wyoming", "WY"),
}

# FARS codes (FARS Analytical User's Manual). WEATHER: 2 rain; 3 sleet/hail, 4 snow,
# 11 blowing snow, 12 freezing rain. LGT_COND: 2 dark not lighted, 3 dark lighted, 6 dark unknown.
FARS_WET, FARS_ICE, FARS_DARK = {2}, {3, 4, 11, 12}, {2, 3, 6}
# HPMS route signing: 2 interstate, 3 US, 4 state route. FARS ROUTE: 1, 2, 3 for the same.
SIGNED = {2: "I", 3: "US", 4: "ST"}
FARS_ROUTE = {1: "I", 2: "US", 3: "ST"}

Crash = collections.namedtuple("Crash", "lat lon wet ice dark cls numbers road")
Section = collections.namedtuple("Section", "route begin miles cls daily kind number qualifier county name line")


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def fetch(url, tries=7):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=300) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code in (400, 403, 404):  # a bad query, or not published (yet)
                raise
            err = e
        except Exception as e:  # network drops: try again
            err = e
        log(f"  retry {i + 1} for {url[:90]}: {err}")
        time.sleep(min(60, 10 * (i + 1)))
    raise IOError(f"couldn't download {url}: {err}")


def num(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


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
    """({state code: [Crash]}, fatal crashes nationwide on road classes 1-6) from accident.csv texts."""
    out, national = collections.defaultdict(list), 0
    for text in texts:
        usable = 0
        for row in csv.DictReader(io.StringIO(text)):
            cls, state = num(row.get("FUNC_SYS")), num(row.get("STATE"))
            if state not in FIPS:
                continue
            national += cls in range(1, 7)
            try:
                lat, lon = float(row["LATITUDE"]), float(row["LONGITUD"])
            except (KeyError, ValueError):
                continue
            if not 15 < lat < 72 or not -180 < lon < -60:  # 77.7777, 88.8888, 99.9999 = unknown
                continue
            wx, light = num(row.get("WEATHER")), num(row.get("LGT_COND"))
            road = (row.get("TWAY_ID") or "").strip()
            # Every route number on the record: "US-31 SR-3" is both.
            numbers = {int(n) for n in re.findall(r"(?<!\d)0*(\d{1,4})(?!\d)", road)} if FARS_ROUTE.get(num(row.get("ROUTE"))) else set()
            out[state].append(Crash(lat, lon, wx in FARS_WET, wx in FARS_ICE, light in FARS_DARK, cls, numbers, road))
            usable += 1
        log(f"  FARS file: {usable} crashes with a location")
        if usable < 20000:
            raise ValueError("a FARS file had too few usable crashes; its columns may have changed")
    return out, national


# ---------- HPMS ----------

def hpms(**query):
    return json.loads(fetch(HPMS_URL + "?" + urllib.parse.urlencode({"$" + k: v for k, v in query.items()})))


def national_miles():
    """Daily miles driven nationwide on the road classes used here. One query per state (all at once times out)."""
    def one(code):
        rows = hpms(select="sum(aadt * sectionlength) as v", where=f"{HPMS_WHERE} AND stateid = {code}")
        return float(rows[0]["v"])
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        return sum(pool.map(one, FIPS))


def fetch_rows(code, cache, where, select):
    """Downloads a state's HPMS rows into cache, one JSON object a line, unless it's there already."""
    if os.path.exists(cache):
        return
    where = f"{where} AND stateid = {code}"
    counts = {r["f_system"]: int(r["n"]) for r in hpms(select="f_system, count(*) as n", where=where, group="f_system")}
    with gzip.open(cache + ".tmp", "wt") as f:
        for cls, n in sorted(counts.items()):
            # Every query reads the whole table, so a few big ones; split by row number, since sorting is slow.
            parts, got = math.ceil(n / PAGE), 0
            for i in range(parts):
                rows = hpms(select=select, where=f"{where} AND f_system = {cls} AND shapeid % {parts} = {i}", limit=n + 1)
                got += len(rows)
                f.writelines(json.dumps(r) + "\n" for r in rows)
            if got != n:
                raise ValueError(f"got {got} of {n} road sections of class {cls}")
    os.replace(cache + ".tmp", cache)
    log(f"  HPMS {FIPS[code][0]}: {sum(counts.values())} sections downloaded")


def fetch_sections(code, work):
    """A state's road sections with traffic, as raw rows (cached)."""
    cache = os.path.join(work, f"hpms{HPMS_YEAR}-{code}.jsonl.gz")
    fetch_rows(code, cache, HPMS_WHERE,
               "route_id,begin_point,sectionlength,county_id,f_system,aadt,route_number,route_signing,"
               "route_qualifier,routename,simplify_preserve_topology(line, 0.0001) as line")
    with gzip.open(cache, "rt") as f:
        return [json.loads(l) for l in f]


def parse_sections(rows):
    out = []
    for r in rows:
        line = (r.get("line") or {})
        parts = [line.get("coordinates")] if line.get("type") == "LineString" else line.get("coordinates") or []
        parts = [[(round(p[0], 5), round(p[1], 5)) for p in part] for part in parts if part and len(part) > 1]
        miles = float(r.get("sectionlength") or 0)
        if not parts or miles <= 0:
            continue
        kind, number = SIGNED.get(num(r.get("route_signing"))), num(r.get("route_number"))
        if not number:
            kind = None
        out.append(Section(r["route_id"], float(r.get("begin_point") or 0), miles, num(r["f_system"]), float(r["aadt"]),
                           kind, number if kind else None, num(r.get("route_qualifier")) if kind else None,
                           num(r.get("county_id")), (r.get("routename") or "").strip(), parts))
    return out


# ---------- rating ----------

def stretches(sections, national_rate):
    """Section indexes grouped into stretches of about STRETCH_MI, or longer on quiet roads."""
    groups = collections.defaultdict(list)
    for i, s in enumerate(sections):
        groups[(s.kind, s.number, s.qualifier, s.county) if s.kind and s.county else (s.route,)].append(i)
    out = []
    for key, idx in groups.items():
        total = sum(sections[i].miles for i in idx)
        n = max(1, min(round(total / STRETCH_MI), int(expected_crashes(sections, idx, national_rate) / STRETCH_EXPECTED)))
        if n == 1:
            out.append(idx)
            continue
        if len(key) == 1:
            order = sorted(idx, key=lambda i: sections[i].begin)
        else:
            # A county's part of a route can be several route ids, each with its own mile points,
            # so it's cut along the direction it runs instead.
            order = [i for _, i in sorted(zip(along_axis([sections[i].line[0][0] for i in idx]), idx))]
        cur, done, k = [], 0.0, 1
        for i in order:
            cur.append(i)
            done += sections[i].miles
            if done >= total * k / n and k < n:
                out.append(cur)
                cur, k = [], k + 1
        if cur:
            out.append(cur)
    return out


def expected_crashes(sections, idx, national_rate):
    """Fatal crashes these sections would have had at the national rate."""
    return sum(sections[i].daily * sections[i].miles for i in idx) * 365.25 * YEARS * national_rate


def along_axis(points):
    """How far along the points' main direction each one is."""
    import numpy as np
    p = np.array(points, dtype=float)
    p[:, 0] *= math.cos(math.radians(p[:, 1].mean()))
    p -= p.mean(axis=0)
    w, v = np.linalg.eigh(p.T @ p)
    return (p @ v[:, 1]).tolist()


def assign(crashes, sections):
    """The section each crash happened on, or None."""
    import numpy as np
    from shapely import STRtree, linestrings, points
    if not sections or not crashes:
        return [None] * len(crashes)
    lat0 = sum(c.lat for c in crashes) / len(crashes)
    kx, ky = 111320 * math.cos(math.radians(lat0)), 110540
    lines, owner = [], []
    for i, s in enumerate(sections):
        for part in s.line:
            lines.append(linestrings([(x * kx, y * ky) for x, y in part]))
            owner.append(i)
    pts = points([(c.lon * kx, c.lat * ky) for c in crashes])
    tree = STRtree(lines)
    ci, li = tree.query(pts, predicate="dwithin", distance=NEAR_SAME_M)
    dist = np.array([pts[c].distance(lines[l]) for c, l in zip(ci, li)])
    best = [(float("inf"), None)] * len(crashes)
    for c, l, d in zip(ci.tolist(), li.tolist(), dist.tolist()):
        crash, s = crashes[c], sections[owner[l]]
        same = s.number is not None and s.number in crash.numbers
        if not same and (d > (NEAR_ANY_M if crash.cls == ANY_CLASS else NEAR_M) or crash.cls not in range(ANY_CLASS, 7)):
            continue  # a crash on a local street isn't the nearby highway's
        cost = d + (0 if same or not crash.numbers else 60) + (0 if s.cls == crash.cls else 30)
        if cost < best[c][0]:
            best[c] = (cost, owner[l])
    return [b[1] for b in best]


def road_name(postal, sections, idx, crashes):
    s = sections[idx[0]]
    if s.kind:
        # Without "Business" or "Bypass": states fill that field in too loosely to say it aloud.
        business = " Business" if s.kind == "I" and s.cls != 1 else ""  # an interstate's old road through town
        return f"{postal if s.kind == 'ST' else s.kind}-{s.number}{business}"
    # Not a numbered route: the name most of it has, else what the crash records call it.
    names = collections.Counter()
    for i in idx:
        names[sections[i].name] += sections[i].miles
    calls = collections.Counter(c.road for c in crashes)
    for name in [n for n, _ in names.most_common()] + [n for n, _ in calls.most_common()]:
        t = tidy_name(name, s.route)
        if t:
            return t
    return ""


def tidy_name(name, route):
    """A name fit to say aloud, or "" ("PERRIN DR" -> "Perrin Dr"; ids like "01090001700N" -> "")."""
    n = re.sub(r"\s+", " ", name or "").strip()
    if n == route or len(n) > 40 or re.search(r"\d{5}|[_*#/;|]|\d[A-Z]{2,}\d", n) or not re.search(r"[A-Za-z]{3}", n):
        return ""
    if re.search(r"unknown|unnamed|not reported|no name", n, re.I):
        return ""
    return " ".join(w if re.fullmatch(r"(?:N|S|E|W|NE|NW|SE|SW|US|FM|CR|SR|RM)", w) else w.capitalize() for w in n.split())


def rate(postal, crashes, sections, national_rate):
    """The listed stretches: dicts with name, cond, lines, plus the figures for the report."""
    where = assign(crashes, sections)
    by_section = collections.defaultdict(list)
    for c, i in zip(crashes, where):
        if i is not None:
            by_section[i].append(c)
    found = []
    for idx in stretches(sections, national_rate):
        mine = [c for i in idx for c in by_section.get(i, ())]
        expected = expected_crashes(sections, idx, national_rate)
        x = (len(mine) + PRIOR) / (expected + PRIOR)
        if len(mine) >= MIN_CRASHES and x >= FLAG_X:
            found.append({
                "name": road_name(postal, sections, idx, mine), "cond": condition(mine),
                "lines": join_lines([p for i in idx for p in sections[i].line]),
                "crashes": len(mine), "expected": expected, "x": x, "miles": sum(sections[i].miles for i in idx),
                "county": sections[idx[0]].county, "class": sections[idx[0]].cls,
            })
    found.sort(key=lambda r: -r["x"])
    return found, sum(i is not None for i in where)


def condition(crashes):
    """What stands out among the crashes, if anything (about half of all fatal crashes are after dark)."""
    n = len(crashes)
    if (k := sum(c.ice for c in crashes)) >= 3 and k >= n * 0.2:
        return "ice"
    if (k := sum(c.wet for c in crashes)) >= 3 and k >= n * 0.35:
        return "wet"
    if sum(c.dark for c in crashes) >= max(4, n * 0.75):
        return "dark"
    return ""


def join_lines(parts):
    """Sections joined into as few lines as possible, simplified to about 10 m, as encoded polylines."""
    from shapely import MultiLineString, line_merge
    parts = [p for p in parts if len(set(p)) > 1]
    merged = line_merge(MultiLineString(parts)).simplify(0.0001)
    lines = merged.geoms if merged.geom_type == "MultiLineString" else [merged]
    return [encode([(y, x) for x, y in l.coords]) for l in lines]


def encode(points):
    """Google encoded polyline, 5 decimals."""
    out, last = [], (0, 0)
    for lat, lon in points:
        now = (round(lat * 1e5), round(lon * 1e5))
        for a, b in zip(now, last):
            v = (a - b) << 1
            v = ~v if a < b else v
            while v >= 0x20:
                out.append(chr((0x20 | (v & 0x1F)) + 63))
                v >>= 5
            out.append(chr(v + 63))
        last = now
    return "".join(out)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--states", default="all", help="all, or slugs separated by commas")
    p.add_argument("--states-file", default=os.path.join(os.path.dirname(__file__), "..", "states.json"))
    p.add_argument("--out", default="hotspots")
    p.add_argument("--work", default="work")
    p.add_argument("--report", help="also write the figures behind each listed stretch to this CSV file")
    p.add_argument("--national-miles", action="store_true", help="print the figure for NATIONAL_DAILY_MILES and stop")
    args = p.parse_args()
    if args.national_miles:
        print(round(national_miles()))
        return

    with open(args.states_file) as f:
        states = json.load(f)["states"]
    want = None if args.states.strip() == "all" else {s.strip() for s in args.states.split(",") if s.strip()}
    states = [s for s in states if want is None or s["slug"] in want]
    if not states:
        sys.exit(f"No states matched {args.states!r}")
    os.makedirs(args.out, exist_ok=True)
    os.makedirs(args.work, exist_ok=True)

    texts = fars_years(args.work)
    years = (min(texts), max(texts))
    crashes, national = parse_fars(texts.values())
    national_rate = national / (NATIONAL_DAILY_MILES * 365.25 * YEARS)
    log(f"National average: {national_rate * 1e8:.3f} fatal crashes per 100 million miles driven ({national} crashes)")

    code_of = {name: code for code, (name, _) in FIPS.items()}
    built = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    report, failed = [], []

    def download(s):
        fetch_sections(code_of[s["name"]], args.work)

    # The downloads are the slow part (the server takes about half a minute a page), so a few run at once.
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        jobs = [(s, pool.submit(download, s)) for s in states]
        for s, job in jobs:
            code = code_of[s["name"]]
            try:
                job.result()
                sections = parse_sections(fetch_sections(code, args.work))
                if not sections:
                    raise ValueError("no road sections")
            except Exception as e:
                log(f"{s['name']}: FAILED, keeping what's published ({e})")
                failed.append(s["slug"])
                continue
            mine = crashes.get(code, [])
            roads, placed = rate(FIPS[code][1], mine, sections, national_rate)
            doc = {
                "format": 2, "region": s["slug"], "name": s["name"], "built": built,
                "sources": [
                    {"name": "NHTSA Fatality Analysis Reporting System (FARS)", "years": years,
                     "url": "https://www.nhtsa.gov/research-data/fatality-analysis-reporting-system-fars"},
                    {"name": "FHWA Highway Performance Monitoring System (HPMS)", "years": [HPMS_YEAR, HPMS_YEAR],
                     "url": "https://data.transportation.gov/d/42um-tgh5"},
                ],
                "rule": f"road stretches of about {STRETCH_MI:.0f} miles (longer on quiet roads) with at least {FLAG_X:g} times the national rate of "
                        "fatal crashes per mile driven",
                "fields": {"name": "road", "cond": "what stands out among its crashes: ice, wet, dark or nothing",
                           "lines": "encoded polylines, 5 decimals"},
                "roads": [{k: r[k] for k in ("name", "cond", "lines")} for r in roads],
            }
            path = os.path.join(args.out, f"{s['slug']}.json")
            with open(path, "w") as f:
                json.dump(doc, f, separators=(",", ":"))
            miles, all_miles = sum(r["miles"] for r in roads), sum(x.miles for x in sections)
            log(f"{s['name']}: {placed} of {len(mine)} fatal crashes placed; {len(roads)} stretches listed, {miles:,.0f} of "
                f"{all_miles:,.0f} miles ({100 * miles / all_miles:.1f}%), {os.path.getsize(path) >> 10} KB")
            report += [{"state": s["slug"], **{k: r[k] for k in ("name", "county", "class", "miles", "crashes", "expected", "x", "cond")}}
                       for r in roads]
    if args.report:
        with open(args.report, "w", newline="") as f:
            w = csv.DictWriter(f, ["state", "name", "county", "class", "miles", "crashes", "expected", "x", "cond"])
            w.writeheader()
            w.writerows({k: round(v, 2) if isinstance(v, float) else v for k, v in r.items()} for r in report)
    if failed:
        log(f"Failed: {','.join(failed)}")
        if len(failed) == len(states):
            sys.exit(1)


if __name__ == "__main__":
    main()
