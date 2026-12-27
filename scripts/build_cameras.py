#!/usr/bin/env python3
"""Builds alpr_cameras.json, the list of license plate reader (ALPR) cameras in each state map pack.

Source: OpenStreetMap nodes tagged surveillance:type=ALPR (usually with man_made=surveillance).
These are the cameras DeFlock (deflock.me) shows; DeFlock's mappers add them to OpenStreetMap.
The file also has a second list, "surveillance": ordinary outdoor cameras (man_made=surveillance),
which the app only marks on the route card's height chart.
Data (c) OpenStreetMap contributors, Open Database License (ODbL).

Input is a state's OpenStreetMap extract (Geofabrik), both in a full map pack build and in the
weekly camera refresh (the public Overpass servers time out on state-sized searches):
    osmium tags-filter region.osm.pbf n/surveillance:type=ALPR,alpr n/man_made=surveillance -o alpr.osm.pbf
    osmium export alpr.osm.pbf -f geojsonseq -a type,id -o alpr.geojsonseq
    build_cameras.py --geojsonseq alpr.geojsonseq --out alpr_cameras.json

Each camera keeps only what the app needs: position, the way it faces (degrees, may be empty when
unknown), who runs it and who made it. Python standard library only.
"""
import argparse
import json
import os
import re
import time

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
    """An ALPR camera, or None for anything else."""
    if tags.get("surveillance:type", "").upper() != "ALPR":
        return None
    return entry(node_id, lat, lon, tags)


def ordinary(node_id, lat, lon, tags):
    """An outdoor surveillance camera that isn't a license plate reader, or None for anything else."""
    kinds = [k.strip().lower() for k in tags.get("surveillance:type", "camera").split(";")]
    # Guards, gunshot detectors and the like are mapped with the same main tag.
    if tags.get("man_made") != "surveillance" or "camera" not in kinds or "alpr" in kinds:
        return None
    if tags.get("surveillance") == "indoor" or tags.get("indoor") == "yes":
        return None
    c = entry(node_id, lat, lon, tags)
    if tags.get("camera:type") == "dome":
        c["dir"] = []  # sees all around
    return c


def entry(node_id, lat, lon, tags):
    c = {"id": int(node_id), "lat": round(float(lat), 6), "lon": round(float(lon), 6), "dir": directions(tags)}
    op = tags.get("operator", "").strip()
    brand = (tags.get("manufacturer") or tags.get("brand") or "").strip()
    if op:
        c["op"] = op[:80]
    if brand:
        c["brand"] = brand[:40]
    return c


def from_geojsonseq(path):
    """The two lists: license plate cameras and ordinary ones."""
    cams, others = [], []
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
            for find, out in ((camera, cams), (ordinary, others)):
                c = find(props.get("@id", 0), lat, lon, props)
                if c:
                    out.append(c)
    return cams, others


def by_id(cams):
    return sorted({c["id"]: c for c in cams}.values(), key=lambda c: c["id"])


def document(cams, others):
    return {
        "format": 1,
        "built": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": "OpenStreetMap surveillance:type=ALPR (as mapped for DeFlock) and man_made=surveillance",
        "license": "ODbL 1.0, (c) OpenStreetMap contributors",
        "cameras": by_id(cams),
        "surveillance": by_id(others),
    }


def write(path, cams, others):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(document(cams, others), f, separators=(",", ":"))
    os.replace(tmp, path)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--geojsonseq", required=True, help="osmium export of one state's camera nodes")
    ap.add_argument("--out", required=True, help="the alpr_cameras.json to write")
    a = ap.parse_args()
    cams, others = from_geojsonseq(a.geojsonseq)
    write(a.out, cams, others)
    print(f"{len(cams)} license plate cameras, {len(others)} other surveillance cameras")


if __name__ == "__main__":
    main()
