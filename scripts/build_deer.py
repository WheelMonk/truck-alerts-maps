#!/usr/bin/env python3
"""Builds deer-<state>.txt.gz: the stretches of road where deer and other animals are hit most, for the app's map and its
spoken heads-up around dawn, dusk and night.

Sources:
  * the state's own crash records with a location (Virginia: VDOT's public crash layer, 2017 on). SOURCES has one entry per state.
  * FHWA HPMS: the state's roads with their daily traffic, read by build_hotspots.py. Local streets have no real traffic
    counts, so they are never listed.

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
Crash records hold only the crashes the police wrote up, a small part of the deer that are hit. So the file says where it
happens more than elsewhere, and a road that isn't in it is not safe. The app must not say so either.

File: "deer 1 <built> <first year>-<last year> <stretches>", then a line per stretch, name TAB "worst" or nothing TAB encoded
polylines (5 decimals) joined by ";", then "end".

Usage: build_deer.py --states virginia --out out/ [--work work/]
       build_deer.py --states virginia --check 2023    (picks from the years before 2023, counts the crashes since then)
Needs numpy and shapely.
"""
import argparse
import collections
import datetime
import gzip
import json
import os
import re
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_hotspots as roads  # noqa: E402

PIECE_MI = 2.0
FLAG_X = 2.0
WORST_X = 3.5
PRIOR = 2.0
MIN_CRASHES = 4
PAGE = 2000

VDOT = "https://services.arcgis.com/p5v98VHDX9Atv3l7/ArcGIS/rest/services/Full_Crash/FeatureServer/0/query"
VDOT_CLASS = {"INT": 1, "OFE": 2, "OPA": 3, "MIA": 4, "MAC": 5, "MIC": 6, "LOC": 7}

# year: when it happened. crash: what build_hotspots.assign needs to find its road.
Hit = collections.namedtuple("Hit", "year crash")


def vdot_hits(rows):
    """Animal crashes from VDOT rows. COLLISION_TYPE holds codes: 10 is a deer, 11 another animal."""
    out = []
    for r in rows:
        lat, lon = r.get("LAT"), r.get("LON")
        if not lat or not lon or not 36 < lat < 40 or not -84 < lon < -75:
            continue
        route = re.search(r"(?:IS|US|SR)0*(\d+)", r.get("RTE_NM") or "")
        year = datetime.datetime.fromtimestamp(r["CRASH_DT"] / 1000, datetime.timezone.utc).year
        out.append(Hit(year, roads.Crash(lat, lon, False, False, False, VDOT_CLASS.get(r.get("FUN")), {int(route[1])} if route else set(), "")))
    return out


def fetch_vdot(work):
    where = "COLLISION_TYPE IN ('10','11')"

    def ask(**q):
        d = json.loads(roads.fetch(VDOT + "?" + urllib.parse.urlencode({"where": where, "f": "json", **q})))
        if "error" in d:
            raise IOError(f"VDOT: {d['error']}")
        return d
    count = ask(returnCountOnly="true")["count"]
    if count < 50000:
        raise ValueError(f"only {count} animal crashes; the layer's codes may have changed")
    rows = []
    for at in range(0, count, PAGE):
        rows += [f["attributes"] for f in ask(outFields="CRASH_DT,LAT,LON,RTE_NM,FUN", returnGeometry="false", orderByFields="OBJECTID",
                                              resultOffset=at, resultRecordCount=PAGE)["features"]]
    if len(rows) != count:
        raise IOError(f"got {len(rows)} of {count} animal crashes")
    return vdot_hits(rows)


# State slug: its FIPS code and where its animal crashes come from.
SOURCES = {"virginia": (51, fetch_vdot)}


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
    return [(roads.road_name(postal, sections, idx, []), times(idx) >= WORST_X, idx) for idx in found], where


def text(stretches, sections, built, years):
    lines = [f"{name}\t{'worst' if worst else ''}\t{';'.join(roads.join_lines([p for i in idx for p in sections[i].line]))}" for name, worst, idx in stretches]
    return "\n".join([f"deer 1 {built} {years[0]}-{years[1]} {len(lines)}", *lines, "end", ""])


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
    for slug in want:
        code, fetch = SOURCES[slug]
        postal = roads.FIPS[code][1]
        hits = fetch(args.work)
        sections = roads.parse_sections(roads.fetch_sections(code, args.work))
        if not sections:
            raise ValueError(f"{slug}: no road sections")
        if args.check:
            check(postal, hits, sections, args.check)
            continue
        found, where = pick(postal, hits, sections)
        years = (min(h.year for h in hits), max(h.year for h in hits))
        body = text(found, sections, datetime.date.today().isoformat(), years)
        path = os.path.join(args.out, f"deer-{slug}.txt.gz")
        with open(path, "wb") as f:
            f.write(gzip.compress(body.encode(), 9, mtime=0))
        listed = {i for _, _, idx in found for i in idx}
        miles, total = sum(sections[i].miles for i in listed), sum(s.miles for s in sections)
        placed = [i for i in where if i is not None]
        print(f"{slug}: {len(placed)} of {len(hits)} animal crashes placed; {len(found)} stretches ({sum(w for _, w, _ in found)} worst), {miles:,.0f} of {total:,.0f} miles "
              f"({100 * miles / total:.1f}%) with {100 * sum(i in listed for i in placed) / len(placed):.0f}% of the crashes; {os.path.getsize(path) >> 10} KB")


if __name__ == "__main__":
    main()
