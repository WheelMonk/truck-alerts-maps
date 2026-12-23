#!/usr/bin/env python3
"""FEMA flood zones: flood_zones.pmtiles for one state, for the app to find the low stretches of a route offline.

Source: FEMA's National Flood Hazard Layer (US government work, no key), read from FEMA's own map service. Only the
Special Flood Hazard Areas are used: land with at least a 1 in 100 chance of flooding in any year (zones A... and V...).
They say where water goes in a big flood, not whether a road is under water now, and FEMA hasn't mapped every county.

The output is vector tiles, layer "flood", with one property:
  z  "w" the floodway, where the water runs deepest and fastest; "c" coast with storm waves (V zones); "a" the rest

Usage: build_flood_zones.py fetch --state virginia --out raw.geojsonseq
       build_flood_zones.py tiles --in raw.geojsonseq --out flood_zones.pmtiles
Needs curl, tippecanoe and Python's shapely. Test: python3 scripts/test_build_flood_zones.py
"""
import argparse
import concurrent.futures
import json
import os
import random
import subprocess
import time

from build_land import CODES, log, polygons, tile_of

LAYER = "https://hazards.fema.gov/arcgis/rest/services/public/NFHL/MapServer/28/query"
# FEMA's map ids start with the state's census number.
FIPS = {
    "AL": "01", "AK": "02", "AZ": "04", "AR": "05", "CA": "06", "CO": "08", "CT": "09", "DE": "10", "DC": "11", "FL": "12",
    "GA": "13", "HI": "15", "ID": "16", "IL": "17", "IN": "18", "IA": "19", "KS": "20", "KY": "21", "LA": "22", "ME": "23",
    "MD": "24", "MA": "25", "MI": "26", "MN": "27", "MS": "28", "MO": "29", "MT": "30", "NE": "31", "NV": "32", "NH": "33",
    "NJ": "34", "NM": "35", "NY": "36", "NC": "37", "ND": "38", "OH": "39", "OK": "40", "OR": "41", "PA": "42", "RI": "44",
    "SC": "45", "SD": "46", "TN": "47", "TX": "48", "UT": "49", "VT": "50", "VA": "51", "WA": "53", "WV": "54", "WI": "55",
    "WY": "56",
}
ZOOM = 12
BATCH = 500
AT_ONCE = 2  # FEMA's server drops connections when asked faster


def ask(tries=7, **form):
    """One answer from FEMA's service. It often drops a connection, and reports many errors with status 200."""
    cmd = ["curl", "-sSf", "--compressed", "--connect-timeout", "30", "--max-time", "300", LAYER]
    for k, v in form.items():
        cmd += ["--data-urlencode", f"{k}={v}"]
    i = dropped = 0
    while True:
        try:
            d = json.loads(subprocess.run(cmd, capture_output=True, check=True).stdout)
            if "error" in d:
                raise RuntimeError(d["error"])
            return d
        except Exception as e:  # noqa: BLE001 - any failure is worth another try
            # A dropped connection (curl 35 or 56) says nothing about this request, so it isn't counted as a failed try.
            if getattr(e, "returncode", 0) in (35, 56) and dropped < 40:
                dropped += 1
                time.sleep(min(2 + dropped, 20) + random.random())
                continue
            i += 1
            if i >= tries:
                raise
            log(f"trying again in {3 << i} s: {getattr(e, 'stderr', b'') or str(e)[:300]}")
            time.sleep((3 << i) + random.random())


def zone(p):
    """The tile's "z" for a record's zone and subtype, or None when it isn't a high-risk area."""
    z, sub = (p.get("FLD_ZONE") or "").strip().upper(), (p.get("ZONE_SUBTY") or "").upper()
    if z[:1] not in ("A", "V") or z.startswith("AREA"):
        return None
    if "FLOODWAY" in sub and "CONTAINED IN STRUCTURE" not in sub:
        return "w"
    return "c" if z.startswith("V") else "a"


def records(ids):
    """The records with these ids, in smaller batches when their shapes are too big for one answer."""
    try:
        d = ask(tries=3 if len(ids) > 1 else 7, objectIds=",".join(map(str, ids)), outFields="OBJECTID,FLD_ZONE,ZONE_SUBTY",
                outSR=4326, geometryPrecision=5, maxAllowableOffset=0.00002, f="geojson")
        feats = d["features"]
        if len(feats) == len(ids):
            return feats
        why = f"got {len(feats)}"
    except Exception as e:  # noqa: BLE001 - a smaller batch may work
        why = type(e).__name__
    if len(ids) == 1:
        raise RuntimeError(f"record {ids[0]}: {why}")
    log(f"batch of {len(ids)}: {why}, splitting it")
    half = len(ids) // 2
    return records(ids[:half]) + records(ids[half:])


def fetch(state, out):
    from shapely import make_valid
    from shapely.geometry import MultiPolygon, mapping, shape
    t = time.time()
    ids = sorted(ask(where=f"DFIRM_ID LIKE '{FIPS[CODES[state]]}%' AND SFHA_TF='T'", returnIdsOnly="true", f="json").get("objectIds") or [])
    if not ids:
        raise RuntimeError(f"{state}: no records")
    kept = 0
    with open(out, "w", encoding="utf-8") as f, concurrent.futures.ThreadPoolExecutor(AT_ONCE) as pool:
        for feats in pool.map(records, [ids[i:i + BATCH] for i in range(0, len(ids), BATCH)]):
            for r in feats:
                z = zone(r["properties"])
                if not z or not r.get("geometry"):
                    continue
                g = shape(r["geometry"])
                parts = polygons(g if g.is_valid else make_valid(g))
                if parts:
                    kept += 1
                    f.write(json.dumps({"type": "Feature", "properties": {"z": z}, "geometry": mapping(MultiPolygon(parts))}) + "\n")
    log(f"{state}: {len(ids):,} records, {kept:,} kept, in {time.time() - t:.0f} s, {os.path.getsize(out) / 1e6:.0f} MB")


def check(src, tiles, most=300):
    """Looks up a point inside [most] of the shapes, the way the app does; a missing one stops the build."""
    from shapely.geometry import Point, shape
    with open(src, encoding="utf-8") as f:
        lines = f.readlines()
    random.Random(1).shuffle(lines)
    tried, missing = 0, []
    for ln in lines:
        if tried == most:
            break
        f = json.loads(ln)
        part = max(polygons(shape(f["geometry"])), key=lambda g: g.area)
        # Slivers narrower than a few tile units (about 2 m each) can vanish when the tile rounds them.
        if part.buffer(-1e-4).is_empty:
            continue
        p = part.buffer(-1e-4).representative_point()
        tried += 1
        x, y = tile_of(p.x, p.y)
        tile = json.loads(subprocess.run(["tippecanoe-decode", tiles, str(ZOOM), str(x), str(y)], capture_output=True, text=True, check=True).stdout)
        if tile["properties"].get("zoom") != ZOOM or not any(
                shape(g["geometry"]).buffer(0).covers(Point(p.x, p.y)) for layer in tile["features"] for g in layer["features"]):
            missing.append((f["properties"], round(p.x, 5), round(p.y, 5)))
    log(f"checked {tried} shapes in the tiles, {len(missing)} missing")
    if missing:
        raise RuntimeError(f"shapes missing from the tiles: {missing[:5]}")


def make_tiles(src, out):
    # The app only looks these up, at the closest zoom; one zoom keeps the file small.
    subprocess.run(["tippecanoe", "-q", "-o", out, "--force", "-l", "flood", f"-Z{ZOOM}", f"-z{ZOOM}",
                    "--no-feature-limit", "--no-tile-size-limit", "--no-tiny-polygon-reduction-at-maximum-zoom",
                    "--simplification-at-maximum-zoom=1", "--name=FEMA flood zones", "--attribution=FEMA NFHL", src], check=True)
    log(f"{out}: {os.path.getsize(out) / 1e6:.1f} MB")
    check(src, out)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("fetch")
    s.add_argument("--state", required=True, choices=CODES, metavar="STATE", help="slug from states.json")
    s.add_argument("--out", required=True)
    s = sub.add_parser("tiles")
    s.add_argument("--in", dest="src", required=True)
    s.add_argument("--out", required=True)
    a = ap.parse_args()
    if a.cmd == "fetch":
        fetch(a.state, a.out)
    else:
        make_tiles(a.src, a.out)


if __name__ == "__main__":
    main()
