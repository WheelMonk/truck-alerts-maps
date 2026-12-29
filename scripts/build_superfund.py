#!/usr/bin/env python3
"""Superfund sites with outlines and alert distances, one small file per state.

Reads two public EPA layers (CC0, no key):
  the National Priorities List (which sites are on it now, their names and cities), refreshed often
  Superfund site boundaries (https://catalog.data.gov/dataset/npl-superfund-site-boundaries-epa), refreshed weekly
Only sites on the final list count, not proposed or deleted (cleaned up) ones.

How close counts, measured from the outline's edge and not from the middle of the site:
  1 mile     sites under 1 square mile, about four in five. EPA counts the people within 1 mile of a site's edge
             (https://www.epa.gov/sites/default/files/2021-02/documents/population-surrounding-superfund-remedial-sites.pdf).
  0.5 mile   sites of 1 to 10 square miles
  0.25 mile  sites over 10 square miles: whole military bases, mining counties and rivers, whose outline already
             takes in a lot of clean land
  0.25 mile  groundwater sites (told by their names): the contamination is in the wells, not in the air or dust.
             Marked "water", so the app can say that.
The smaller three are our own choice. This says nothing about the risk at any one spot.

Output: superfund-<state>.txt.gz (gzipped text) for every state, plus superfund-index.json. A site is in the file of
every state its alert distance reaches.
  superfund 1 <date> <number of sites>
  <EPA id> <miles> <square miles> <water or land> <name> <city, ST> <lat,lon lat,lon ...;ring;ring>   (tabs between)
  end

Needs shapely.
"""
import argparse
import collections
import datetime
import gzip
import json
import math
import os
import re
import subprocess
import sys
import urllib.parse

import shapely
from shapely.geometry import Point, Polygon, shape

import build_cell_sites as census

BASE = "https://services.arcgis.com/cJ9YHowT8TU7DUyn/arcgis/rest/services/"
SITES = BASE + "Superfund_National_Priorities_List_(NPL)_Sites_with_Status_Information/FeatureServer/0"
OUTLINES = BASE + "FAC_Superfund_Site_Boundaries_EPA_Public/FeatureServer/0"
PAGE = 200
MI_PER_DEG = 69.05
TOLERANCE_MI = 0.012  # about 20 m
MIN_HOLE_SQMI = 0.25
# The San Gabriel and San Fernando Valley sites are Los Angeles County's polluted drinking water wells, under whole cities.
GROUNDWATER = re.compile(r"ground ?water|well ?field|water supply|\bplume\b|\bwells?\b|^san (gabriel|fernando) valley", re.I)
# "(USDOE)", "(US Army)": who ran it, which only clutters the spoken name.
AGENCY = re.compile(r"\s*\((?:US|U\.S\.)[A-Za-z/. ]*\)")


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def features(layer, fields):
    out = []
    while True:
        q = urllib.parse.urlencode({"where": "1=1", "outFields": fields, "outSR": 4326, "f": "geojson",
                                    "orderByFields": "ObjectId2" if layer == SITES else "OBJECTID",
                                    "resultOffset": len(out), "resultRecordCount": PAGE})
        url = urllib.parse.quote(layer, safe=":/()") + "/query?" + q
        page = json.loads(subprocess.run(["curl", "-fsS", "--retry", "6", "--retry-all-errors", "--max-time", "180", url],
                                         check=True, capture_output=True).stdout)
        if "features" not in page:
            sys.exit(f"EPA's server answered with an error: {json.dumps(page)[:300]}")
        out += page["features"]
        if len(page["features"]) < PAGE and not page.get("properties", {}).get("exceededTransferLimit"):
            return out


def radius(name, sqmi):
    if GROUNDWATER.search(name) or sqmi > 10:
        return 0.25
    return 1 if sqmi < 1 else 0.5


def flat(geom, lat, lon, back=False):
    """Degrees to miles around a point, or back."""
    kx, ky = MI_PER_DEG * math.cos(math.radians(lat)), MI_PER_DEG
    if back:
        return shapely.transform(geom, lambda c: c / [kx, ky] + [lon, lat])
    return shapely.transform(geom, lambda c: (c - [lon, lat]) * [kx, ky])


def polygons(geom):
    # Twice, for a MultiPolygon inside a GeometryCollection (make_valid gives those).
    return [g for g in shapely.get_parts(shapely.get_parts([geom])) if isinstance(g, Polygon) and g.area > 0]


def outline(shapes, lat, lon):
    """(simplified outline in degrees, square miles) of a site's [shapes]; a small square on its map point without any."""
    parts = [p for s in shapes for p in polygons(shapely.make_valid(flat(shapely.force_2d(s), lat, lon)))]
    if not parts:
        return flat(Point(0, 0).buffer(0.02, quad_segs=1), lat, lon, back=True), 0.0
    whole = shapely.union_all(parts)
    simple = shapely.simplify(whole, TOLERANCE_MI, preserve_topology=True)
    simple = shapely.union_all([Polygon(p.exterior, [h for h in p.interiors if Polygon(h).area >= MIN_HOLE_SQMI]) for p in polygons(simple)])
    return flat(simple, lat, lon, back=True), whole.area


def text(sites, date):
    lines = [f"superfund 1 {date} {len(sites)}"]
    for s in sorted(sites, key=lambda s: s["id"]):
        rings = [r for p in polygons(s["outline"]) for r in (p.exterior, *p.interiors)]
        # The last point repeats the first: left out.
        shape_text = ";".join(" ".join(f"{y:.5f},{x:.5f}" for x, y in list(r.coords)[:-1]) for r in rings)
        lines.append("\t".join([s["id"], f"{s['radius']:g}", f"{s['sqmi']:.2f}", "water" if GROUNDWATER.search(s["name"]) else "land",
                                s["name"], s["city"], shape_text]))
    return "\n".join(lines + ["end", ""])


def clean(name):
    return re.sub(r"\s+", " ", AGENCY.sub("", name)).strip()


def build(listed, drawn, states):
    """The sites, each with the slugs of the states it belongs to. [states]: slug -> (name, abbreviation, shape)."""
    shapes = collections.defaultdict(list)
    for f in drawn:
        if f["geometry"]:
            shapes[(f["properties"]["EPA_ID"] or "").strip()].append(shape(f["geometry"]))
    abbr = {name: ab for name, ab, _ in states.values()}
    out, undrawn = [], []
    for f in listed:
        p = f["properties"]
        if p["Status"] != "NPL Site" or p["State"] not in abbr:
            continue  # proposed, deleted, or in a territory we have no map for
        lat, lon, name = p["Latitude"], p["Longitude"], clean(p["Site_Name"])
        if p["Site_EPA_ID"] not in shapes:
            undrawn.append(f"{name} ({abbr[p['State']]})")
        geom, sqmi = outline(shapes[p["Site_EPA_ID"]], lat, lon)
        r = radius(name, sqmi)
        reach = flat(flat(geom, lat, lon).buffer(r), lat, lon, back=True)
        slugs = {s for s, (n, _, area) in states.items() if n == p["State"] or area.intersects(reach)}
        out.append({"id": p["Site_EPA_ID"], "name": name, "city": f"{clean(p['City'])}, {abbr[p['State']]}", "radius": r,
                    "sqmi": sqmi, "outline": geom, "states": slugs})
    return out, undrawn


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--work", default="work")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    os.makedirs(a.work, exist_ok=True)

    here = os.path.dirname(os.path.abspath(__file__))
    rings = census.census_outlines(a.work)
    states = {}
    for st in json.load(open(os.path.join(here, "..", "states.json")))["states"]:
        # Even-odd over the rings, like the other scripts.
        area = shapely.make_valid(shapely.symmetric_difference_all([shapely.make_valid(Polygon(r)) for r in rings[st["name"]]]))
        shapely.prepare(area)
        states[st["slug"]] = (st["name"], ABBR[st["name"]], area)

    listed = features(SITES, "Site_Name,Site_EPA_ID,State,City,Status,Longitude,Latitude")
    drawn = features(OUTLINES, "EPA_ID")
    sites, undrawn = build(listed, drawn, states)
    log(f"{len(sites)} sites. No outline, so 1 mile around EPA's point: {', '.join(undrawn) or 'none'}")
    # A renamed status or column would quietly empty the list; December 2026 has 1,315 in the states, 14 undrawn.
    if len(sites) < 1_100 or len(undrawn) > 100:
        sys.exit("Far fewer sites or outlines than expected: did EPA change its layers?")

    date = datetime.date.today().isoformat()
    index = {"format": 1, "date": date, "sites": len(sites), "without_outline": undrawn,
             "by_radius_miles": dict(sorted(collections.Counter(str(s["radius"]) for s in sites).items())), "states": {}}
    for slug in states:
        mine = [s for s in sites if slug in s["states"]]
        data = gzip.compress(text(mine, date).encode(), 9, mtime=0)
        with open(os.path.join(a.out, f"superfund-{slug}.txt.gz"), "wb") as f:
            f.write(data)
        index["states"][slug] = {"sites": len(mine), "bytes": len(data)}
    with open(os.path.join(a.out, "superfund-index.json"), "w") as f:
        json.dump(index, f, indent=1)


ABBR = dict(x.rsplit(" ", 1) for x in (
    "Alabama AL,Alaska AK,Arizona AZ,Arkansas AR,California CA,Colorado CO,Connecticut CT,Delaware DE,District of Columbia DC,"
    "Florida FL,Georgia GA,Hawaii HI,Idaho ID,Illinois IL,Indiana IN,Iowa IA,Kansas KS,Kentucky KY,Louisiana LA,Maine ME,"
    "Maryland MD,Massachusetts MA,Michigan MI,Minnesota MN,Mississippi MS,Missouri MO,Montana MT,Nebraska NE,Nevada NV,"
    "New Hampshire NH,New Jersey NJ,New Mexico NM,New York NY,North Carolina NC,North Dakota ND,Ohio OH,Oklahoma OK,Oregon OR,"
    "Pennsylvania PA,Rhode Island RI,South Carolina SC,South Dakota SD,Tennessee TN,Texas TX,Utah UT,Vermont VT,Virginia VA,"
    "Washington WA,West Virginia WV,Wisconsin WI,Wyoming WY").split(","))

if __name__ == "__main__":
    main()
