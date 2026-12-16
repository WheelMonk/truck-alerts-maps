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


def overpass(code):
    q = (f'[out:json][timeout:300];area["ISO3166-2"="US-{code}"]["boundary"="administrative"]->.a;'
         f'node["surveillance:type"="ALPR"](area.a);out;')
    body = urllib.parse.urlencode({"data": q}).encode()
    last = None
    for attempt in range(6):
        url = OVERPASS[attempt % len(OVERPASS)]
        try:
            req = urllib.request.Request(url, data=body, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=360) as r:
                data = json.load(r)
            if "remark" in data and "error" in data["remark"].lower():
                raise RuntimeError(data["remark"])
            return [c for c in (camera(e["id"], e["lat"], e["lon"], e.get("tags", {}))
                                for e in data.get("elements", []) if e.get("type") == "node") if c]
        except (urllib.error.URLError, TimeoutError, RuntimeError, ValueError) as e:
            last = e
            print(f"  {url}: {e}; trying again", file=sys.stderr)
            time.sleep(30 * (attempt + 1))
    raise RuntimeError(f"Overpass failed for US-{code}: {last}")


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
    failed = []
    for s in states:
        if want is not None and s["slug"] not in want:
            continue
        code = STATE_CODES.get(s["name"])
        if not code:
            print(f"{s['slug']}: no state code, skipped")
            continue
        try:
            cams = overpass(code)
        except RuntimeError as e:
            print(f"{s['slug']}: {e}", file=sys.stderr)
            failed.append(s["slug"])
            continue
        write(os.path.join(a.out, s["slug"] + ".json"), cams)
        print(f"{s['slug']}: {len(cams)} cameras")
        time.sleep(5)  # be gentle with the free Overpass servers
    if failed:
        print("Failed: " + ",".join(failed), file=sys.stderr)
        # Partial results are still published; fail only if nothing worked.
        if len(failed) == len([s for s in states if want is None or s["slug"] in want]):
            sys.exit(1)


if __name__ == "__main__":
    main()
