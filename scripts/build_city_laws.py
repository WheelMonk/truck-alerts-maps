#!/usr/bin/env python3
"""
City and county law bans for the app's route laws card.

legal/city-laws.csv is hand-kept: one row per local rule (state, place or county, Census name,
topic, level 0-2, short text, detail, source). This script adds each place's outline from the US
Census cartographic boundary files (cities = "places", counties), simplified to about 50 m, and
writes one file:

    city-laws.json   {"format": 1, "checked": ..., "areas": [{"id", "name", "state", "kind",
                      "bbox": [minLat, minLon, maxLat, maxLon], "rings": [[lat, lon, lat, lon, ...]],
                      "rules": [{"topic", "level", "short", "detail", "source"}]}], "missing": [...]}

Rows whose name isn't found in the Census file are listed under "missing" (and fail a test build),
so a typo can't silently drop a ban.

    python3 scripts/build_city_laws.py --out out --work work
"""
import argparse
import csv
import hashlib
import json
import os
import sys
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from build_cell_sites import fetch, read_dbf, read_shp_polygons  # noqa: E402

PLACE_URLS = [
    "https://www2.census.gov/geo/tiger/GENZ2024/shp/cb_2024_us_place_500k.zip",
    "https://www2.census.gov/geo/tiger/GENZ2023/shp/cb_2023_us_place_500k.zip",
]
COUNTY_URLS = [
    "https://www2.census.gov/geo/tiger/GENZ2024/shp/cb_2024_us_county_500k.zip",
    "https://www2.census.gov/geo/tiger/GENZ2023/shp/cb_2023_us_county_500k.zip",
]
FIPS = {"01": "AL", "02": "AK", "04": "AZ", "05": "AR", "06": "CA", "08": "CO", "09": "CT", "10": "DE", "11": "DC", "12": "FL",
        "13": "GA", "15": "HI", "16": "ID", "17": "IL", "18": "IN", "19": "IA", "20": "KS", "21": "KY", "22": "LA", "23": "ME",
        "24": "MD", "25": "MA", "26": "MI", "27": "MN", "28": "MS", "29": "MO", "30": "MT", "31": "NE", "32": "NV", "33": "NH",
        "34": "NJ", "35": "NM", "36": "NY", "37": "NC", "38": "ND", "39": "OH", "40": "OK", "41": "OR", "42": "PA", "44": "RI",
        "45": "SC", "46": "SD", "47": "TN", "48": "TX", "49": "UT", "50": "VT", "51": "VA", "53": "WA", "54": "WV", "55": "WI",
        "56": "WY"}
TOLERANCE_DEG = 0.0005  # ~50 m
CHECKED = "2026-12"
TOPICS = {"handgun", "rifle", "magazine", "knife", "kratom", "hemp", "marijuana", "body_armor", "radar", "laser",
          "tint", "light_bar", "phone", "studs"}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def simplify(ring, tol):
    """Douglas-Peucker on [(lon, lat)], keeping the ends."""
    if len(ring) < 4:
        return ring
    keep = [False] * len(ring)
    keep[0] = keep[-1] = True
    stack = [(0, len(ring) - 1)]
    while stack:
        a, b = stack.pop()
        (x1, y1), (x2, y2) = ring[a], ring[b]
        dx, dy = x2 - x1, y2 - y1
        n2 = dx * dx + dy * dy
        best, idx = -1.0, -1
        for i in range(a + 1, b):
            x, y = ring[i]
            if n2 == 0:
                d = (x - x1) ** 2 + (y - y1) ** 2
            else:
                t = max(0.0, min(1.0, ((x - x1) * dx + (y - y1) * dy) / n2))
                d = (x - x1 - t * dx) ** 2 + (y - y1 - t * dy) ** 2
            if d > best:
                best, idx = d, i
        if idx >= 0 and best > tol * tol:
            keep[idx] = True
            stack += [(a, idx), (idx, b)]
    return [p for p, k in zip(ring, keep) if k]


def load(urls, work, name):
    z = zipfile.ZipFile(fetch(urls, os.path.join(work, name)))
    shp = next(n for n in z.namelist() if n.endswith(".shp"))
    dbf = next(n for n in z.namelist() if n.endswith(".dbf"))
    return read_dbf(z.read(dbf)), read_shp_polygons(z.read(shp))


def read_rows(path):
    rows = []
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            if not r.get("state"):
                continue
            if r["topic"] not in TOPICS:
                raise SystemExit(f"Unknown topic {r['topic']!r} in {r}")
            if r["kind"] not in ("place", "county"):
                raise SystemExit(f"Kind must be place or county: {r}")
            rows.append(r)
    return rows


def build(rows, places, counties):
    """places/counties: (dbf rows, polygons). Returns (areas, missing)."""
    index = {}
    for kind, (recs, polys) in (("place", places), ("county", counties)):
        for rec, rings in zip(recs, polys):
            key = (kind, rec.get("STUSPS") or FIPS.get(rec.get("STATEFP", ""), ""), rec.get("NAME", ""))
            # Some names repeat in a state (a city and a village): keep the biggest.
            size = sum(len(r) for r in rings)
            if key not in index or size > index[key][1]:
                index[key] = (rings, size)
    areas, missing = {}, []
    for r in rows:
        key = (r["kind"], r["state"], r["name"])
        if key not in index:
            missing.append(f"{r['state']} {r['kind']} {r['name']}")
            continue
        aid = f"{r['state']}-{r['kind']}-{r['name']}".lower().replace(" ", "-")
        a = areas.get(aid)
        if a is None:
            rings = [simplify(ring, TOLERANCE_DEG) for ring in index[key][0]]
            rings = [ring for ring in rings if len(ring) >= 4]
            lats = [y for ring in rings for _, y in ring]
            lons = [x for ring in rings for x, _ in ring]
            label = f"{r['name']} County" if r["kind"] == "county" else r["name"]
            a = areas[aid] = {
                "id": aid, "name": label, "state": r["state"], "kind": r["kind"],
                "bbox": [round(min(lats), 4), round(min(lons), 4), round(max(lats), 4), round(max(lons), 4)],
                "rings": [[round(v, 4) for x, y in ring for v in (y, x)] for ring in rings],
                "rules": [],
            }
        a["rules"].append({"topic": r["topic"], "level": int(r["level"]), "short": r["short"],
                           "detail": r["detail"], "source": r["source"]})
    return sorted(areas.values(), key=lambda a: a["id"]), missing


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    ap.add_argument("--csv", default=os.path.join(root, "legal", "city-laws.csv"))
    ap.add_argument("--out", default="out")
    ap.add_argument("--work", default="work")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    os.makedirs(a.work, exist_ok=True)
    rows = read_rows(a.csv)
    states = {r["state"] for r in rows}
    log(f"{len(rows)} rules in {len(states)} states")
    places = load(PLACE_URLS, a.work, "places.zip")
    counties = load(COUNTY_URLS, a.work, "counties.zip")
    areas, missing = build(rows, places, counties)
    doc = {"format": 1, "checked": CHECKED,
           "note": "Hand-kept list of city and county law bans; outlines from US Census cartographic boundary files (public domain).",
           "areas": areas, "missing": missing}
    body = json.dumps(doc, separators=(",", ":"))
    with open(os.path.join(a.out, "city-laws.json"), "w") as f:
        f.write(body)
    index = {"areas": len(areas), "rules": sum(len(x["rules"]) for x in areas), "missing": missing,
             "bytes": len(body), "sha256": hashlib.sha256(body.encode()).hexdigest()}
    with open(os.path.join(a.out, "city-laws-index.json"), "w") as f:
        json.dump(index, f, indent=1)
    log(json.dumps(index, indent=1))
    for m in missing:
        log(f"NOT FOUND in Census files: {m}")


if __name__ == "__main__":
    main()
