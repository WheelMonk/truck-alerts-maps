#!/usr/bin/env python3
"""Builds alpr_cameras.json, the list of license plate reader (ALPR) cameras in each state map pack.

Source: OpenStreetMap nodes tagged surveillance:type=ALPR (usually with man_made=surveillance).
These are the cameras DeFlock (deflock.me) shows; DeFlock's mappers add them to OpenStreetMap.
Data (c) OpenStreetMap contributors, Open Database License (ODbL).

Two ways in:
  * From a state's OpenStreetMap extract during a full map pack build (no extra download):
      osmium tags-filter region.osm.pbf n/surveillance:type=ALPR -o alpr.osm.pbf
      osmium export alpr.osm.pbf -f geojsonseq -a type,id -o alpr.geojsonseq
      build_cameras.py --geojsonseq alpr.geojsonseq --out pack/alpr_cameras.json
  * From the Overpass API, for the weekly refresh that doesn't rebuild the maps:
      build_cameras.py --overpass --states all --out cameras/      (writes cameras/<slug>.json)

Each camera keeps only what the app needs: position, the way it faces (degrees, may be empty when
unknown), who runs it and who made it. Python standard library only.
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

UA = "TruckAlertsMaps/1.0 (ALPR camera list builder; github.com/WheelMonk/truck-alerts-maps)"
OVERPASS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
]

# ISO 3166-2 codes, by state name as in states.json (Overpass finds a state by its boundary's code).
STATE_CODES = {
    "Alabama": "AL", "Alaska": "AK", "Arizona": "AZ", "Arkansas": "AR", "California": "CA", "Colorado": "CO",
    "Connecticut": "CT", "Delaware": "DE", "District of Columbia": "DC", "Florida": "FL", "Georgia": "GA",
    "Hawaii": "HI", "Idaho": "ID", "Illinois": "IL", "Indiana": "IN", "Iowa": "IA", "Kansas": "KS",
    "Kentucky": "KY", "Louisiana": "LA", "Maine": "ME", "Maryland": "MD", "Massachusetts": "MA",
    "Michigan": "MI", "Minnesota": "MN", "Mississippi": "MS", "Missouri": "MO", "Montana": "MT",
    "Nebraska": "NE", "Nevada": "NV", "New Hampshire": "NH", "New Jersey": "NJ", "New Mexico": "NM",
    "New York": "NY", "North Carolina": "NC", "North Dakota": "ND", "Ohio": "OH", "Oklahoma": "OK",
    "Oregon": "OR", "Pennsylvania": "PA", "Rhode Island": "RI", "South Carolina": "SC", "South Dakota": "SD",
    "Tennessee": "TN", "Texas": "TX", "Utah": "UT", "Vermont": "VT", "Virginia": "VA", "Washington": "WA",
    "West Virginia": "WV", "Wisconsin": "WI", "Wyoming": "WY",
}

COMPASS = {
    "N": 0, "NNE": 22.5, "NE": 45, "ENE": 67.5, "E": 90, "ESE": 112.5, "SE": 135, "SSE": 157.5,
    "S": 180, "SSW": 202.5, "SW": 225, "WSW": 247.5, "W": 270, "WNW": 292.5, "NW": 315, "NNW": 337.5,
}


def one_direction(v):
    """'45', '45.5', 'NE', or a range '300-60' (its middle). None if it can't be read."""
    v = v.strip().upper()
    if not v:
        return None
    if v in COMPASS:
        return float(COMPASS[v])
    m = re.fullmatch(r"(-?\d+(?:\.\d+)?)", v)
    if m:
        return float(m.group(1)) % 360
    m = re.fullmatch(r"(\w+|\d+(?:\.\d+)?)\s*-\s*(\w+|\d+(?:\.\d+)?)", v)
    if m:
        a, b = one_direction(m.group(1)), one_direction(m.group(2))
        if a is None or b is None:
            return None
        span = (b - a) % 360
        return (a + span / 2) % 360
    return None


def directions(tags):
    """Every way the camera faces, from camera:direction or direction ('90;270' gives two)."""
    raw = tags.get("camera:direction") or tags.get("direction") or ""
    out = []
    for part in raw.split(";"):
        d = one_direction(part)
        if d is not None and round(d, 1) not in out:
            out.append(round(d, 1))
    return out


def camera(node_id, lat, lon, tags):
    if tags.get("surveillance:type", "").upper() != "ALPR":
        return None
    c = {"id": int(node_id), "lat": round(float(lat), 6), "lon": round(float(lon), 6), "dir": directions(tags)}
    op = tags.get("operator", "").strip()
    brand = (tags.get("manufacturer") or tags.get("brand") or "").strip()
    if op:
        c["op"] = op[:80]
    if brand:
        c["brand"] = brand[:40]
    return c


def from_geojsonseq(path):
    cams = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip().lstrip("\x1e")
            if not line:
                continue
            feat = json.loads(line)
            geom = feat.get("geometry") or {}
            if geom.get("type") != "Point":
                continue
            props = feat.get("properties") or {}
            if props.get("@type", "node") != "node":
                continue
            lon, lat = geom["coordinates"][:2]
            c = camera(props.get("@id", 0), lat, lon, props)
            if c:
                cams.append(c)
    return cams


def overpass_query(codes):
    """One request for every wanted state: the server loops over the state boundaries itself.
    Asking state by state was too slow (51 heavy area searches, each queued separately)."""
    areas = "".join(f'area["ISO3166-2"="US-{c}"]["boundary"="administrative"];' for c in codes)
    return (f'[out:json][timeout:1500][maxsize:1073741824];({areas})->.states;'
            f'foreach.states->.s(.s out tags;node["surveillance:type"="ALPR"](area.s);out;);')


def split_by_state(data):
    """Elements come as: a state's area (with its ISO3166-2 code), then that state's cameras."""
    out, code = {}, None
    for e in data.get("elements", []):
        if e.get("type") == "area":
            code = (e.get("tags") or {}).get("ISO3166-2", "").replace("US-", "")
            out.setdefault(code, [])
        elif e.get("type") == "node" and code:
            c = camera(e["id"], e["lat"], e["lon"], e.get("tags", {}))
            if c:
                out[code].append(c)
    return out


def overpass(codes):
    body = urllib.parse.urlencode({"data": overpass_query(codes)}).encode()
    last = None
    for attempt in range(len(OVERPASS) * 2):
        url = OVERPASS[attempt % len(OVERPASS)]
        t0 = time.time()
        try:
            req = urllib.request.Request(url, data=body, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=1600) as r:
                data = json.load(r)
            remark = data.get("remark", "")
            if "error" in remark.lower() or "timed out" in remark.lower():
                raise RuntimeError(remark)
            print(f"{url}: answered in {time.time() - t0:.0f} s", flush=True)
            return split_by_state(data)
        except (urllib.error.URLError, TimeoutError, RuntimeError, ValueError, OSError) as e:
            last = e
            print(f"{url}: {e} after {time.time() - t0:.0f} s; trying the next server", file=sys.stderr, flush=True)
            time.sleep(60)
    raise RuntimeError(f"Overpass failed: {last}")


def document(cams):
    cams = sorted({c["id"]: c for c in cams}.values(), key=lambda c: c["id"])
    return {
        "format": 1,
        "built": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": "OpenStreetMap surveillance:type=ALPR (as mapped for DeFlock)",
        "license": "ODbL 1.0, (c) OpenStreetMap contributors",
        "cameras": cams,
    }


def write(path, cams):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(document(cams), f, separators=(",", ":"))
    os.replace(tmp, path)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--geojsonseq", help="osmium export of one state's ALPR nodes")
    ap.add_argument("--overpass", action="store_true", help="fetch each state from the Overpass API")
    ap.add_argument("--states", default="all", help="with --overpass: all, or slugs separated by commas")
    ap.add_argument("--states-file", default=os.path.join(os.path.dirname(__file__), "..", "states.json"))
    ap.add_argument("--out", required=True, help="a file with --geojsonseq, a folder with --overpass")
    a = ap.parse_args()

    if a.geojsonseq:
        cams = from_geojsonseq(a.geojsonseq)
        write(a.out, cams)
        print(f"{len(cams)} cameras")
        return

    if not a.overpass:
        ap.error("give --geojsonseq or --overpass")
    with open(a.states_file, encoding="utf-8") as f:
        states = json.load(f)["states"]
    want = None if a.states.strip() == "all" else {s.strip() for s in a.states.split(",") if s.strip()}
    os.makedirs(a.out, exist_ok=True)
    picked = [s for s in states if want is None or s["slug"] in want]
    codes = {s["slug"]: STATE_CODES[s["name"]] for s in picked if s["name"] in STATE_CODES}
    by_code = overpass(sorted(set(codes.values())))
    missing = []
    for slug, code in codes.items():
        if code not in by_code:
            # The state's boundary wasn't found, so an empty list would wrongly wipe its cameras.
            missing.append(slug)
            continue
        write(os.path.join(a.out, slug + ".json"), by_code[code])
        print(f"{slug}: {len(by_code[code])} cameras", flush=True)
    if missing:
        print("No state boundary found for: " + ",".join(missing), file=sys.stderr)
        if len(missing) == len(codes):
            sys.exit(1)


if __name__ == "__main__":
    main()
