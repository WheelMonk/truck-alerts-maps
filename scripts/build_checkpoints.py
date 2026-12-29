#!/usr/bin/env python3
"""Builds border-checkpoints.json: the fixed Border Patrol checkpoints on highways inside the US.

The list is kept by hand in legal/border-checkpoints.csv, because no agency publishes one. It was put together from
Wikipedia's list and CBP's station pages, and checked against the places where CBP has checkpoint plate readers
(the Electronic Frontier Foundation's border surveillance data, on OpenStreetMap as unsigned_ref:US:eff=CHK...).

This script puts each checkpoint on its road: the nearest piece of an OpenStreetMap road with the right number that
runs the way the checkpoint faces (they only stop traffic going away from the border). That gives the exact spot and
heading, and stops the build when a row is on the wrong road. It also names checkpoints on OpenStreetMap that aren't
in the CSV, so they can be looked into and added by hand. Data (c) OpenStreetMap contributors, ODbL.

    build_checkpoints.py --out border-checkpoints.json --state texas --roads roads.geojsonseq --mapped mapped.geojsonseq ...
(--state, --roads and --mapped once per state.) Python standard library only.
"""
import argparse
import csv
import json
import math
import os
import re
import sys
import time

CSV = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "legal", "border-checkpoints.csv")
COMPASS = {"N": 0, "NE": 45, "E": 90, "SE": 135, "S": 180, "SW": 225, "W": 270, "NW": 315}
MAX_OFF_M = 200  # a listed spot farther than this from its road is a mistake
MAX_TURN_DEG = 60  # the road may run this far off the listed direction
KNOWN_M = 2000  # a mapped checkpoint this close to a listed one is the same


def read_csv(path=CSV):
    with open(path, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    if len({r["id"] for r in rows}) != len(rows):
        raise ValueError("Two checkpoints have the same id")
    for r in rows:
        r["lat"], r["lon"], r["deg"] = float(r["lat"]), float(r["lon"]), COMPASS[r["dir"]]
        if r["status"] not in ("open", "closed"):
            raise ValueError(f"{r['id']}: status is open or closed")
    return rows


def features(path):
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip("\x1e\n ")
            if line:
                yield json.loads(line)


def turn(a, b):
    d = abs(a - b) % 360
    return 360 - d if d > 180 else d


def is_road(row, props):
    want = {w.strip().lower() for w in row["refs"].split(";")}
    refs = {x.strip().lower() for x in re.split(";", props.get("ref") or "")}
    name = (props.get("name") or "").lower()
    return bool(want & refs) or any(not re.search(r"\d", w) and w in name for w in want)


def place(row, line, oneway):
    """(meters off, lat, lon, heading) of the nearest spot on [line] going the row's way, or None."""
    k = 111320 * math.cos(math.radians(row["lat"]))
    pts = [((x - row["lon"]) * k, (y - row["lat"]) * 110574) for x, y, *_ in line]
    best = None
    for (ax, ay), (bx, by) in zip(pts, pts[1:]):
        dx, dy = bx - ax, by - ay
        size = dx * dx + dy * dy
        if size == 0:
            continue
        t = max(0, min(1, -(ax * dx + ay * dy) / size))
        x, y = ax + t * dx, ay + t * dy
        way = math.degrees(math.atan2(dx, dy)) % 360
        ways = {"yes": [way], "-1": [(way + 180) % 360]}.get(oneway, [way, (way + 180) % 360])
        heading = min(ways, key=lambda h: turn(h, row["deg"]))
        off = math.hypot(x, y)
        if turn(heading, row["deg"]) <= MAX_TURN_DEG and (best is None or off < best[0]):
            best = (off, row["lat"] + y / 110574, row["lon"] + x / k, heading)
    return best


def snap(rows, roads):
    """Puts each row on its road; gives (placed, ids with no such road close by)."""
    best = {}
    for f in roads:
        if f["geometry"]["type"] != "LineString":
            continue
        line, props = f["geometry"]["coordinates"], f["properties"]
        for r in rows:
            if min(abs(x - r["lon"]) + abs(y - r["lat"]) for x, y, *_ in (line[0], line[-1])) > 0.5 or not is_road(r, props):
                continue
            p = place(r, line, props.get("oneway"))
            if p and p[0] <= MAX_OFF_M and (r["id"] not in best or p[0] < best[r["id"]][0]):
                best[r["id"]] = p
    return best, [r["id"] for r in rows if r["id"] not in best]


def unlisted(rows, mapped):
    """Checkpoints on OpenStreetMap that aren't in the CSV (closed ones count as listed)."""
    out = []
    for f in mapped:
        p = f["properties"]
        plate_reader = (p.get("unsigned_ref:US:eff") or "").startswith("CHK")
        patrol = p.get("police") == "checkpoint" and "border" in (p.get("operator") or "").lower()
        if not (plate_reader or patrol):
            continue
        c = f["geometry"]["coordinates"]
        while isinstance(c[0], list):
            c = c[0]
        near = min(math.hypot((c[0] - r["lon"]) * 111320 * math.cos(math.radians(r["lat"])), (c[1] - r["lat"]) * 110574) for r in rows)
        if near > KNOWN_M:
            out.append(f"{c[1]:.5f},{c[0]:.5f} {p.get('unsigned_ref:US:eff') or p.get('name') or p.get('operator')}")
    return sorted(set(out))


def document(rows, best, today):
    return {
        "format": 1, "built": today, "source": "Wikipedia, CBP, EFF; roads (c) OpenStreetMap contributors (ODbL)",
        "checkpoints": [
            {"id": r["id"], "state": r["state"], "road": r["road"], "place": r["place"],
             "lat": round(best[r["id"]][1], 5), "lon": round(best[r["id"]][2], 5), "heading": round(best[r["id"]][3])}
            for r in rows
        ],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--state", action="append", default=[])
    ap.add_argument("--roads", action="append", default=[])
    ap.add_argument("--mapped", action="append", default=[])
    a = ap.parse_args()
    rows = read_csv()
    open_rows = [r for r in rows if r["status"] == "open"]
    if {r["state"] for r in open_rows} - set(a.state) or not len(a.state) == len(a.roads) == len(a.mapped):
        sys.exit("Give --state, --roads and --mapped for every state in the CSV")
    best, bad = {}, []
    for state, roads, mapped in zip(a.state, a.roads, a.mapped):
        b, missing = snap([r for r in open_rows if r["state"] == state], features(roads))
        best.update(b)
        bad += missing
        for u in unlisted(rows, features(mapped)):
            print(f"::warning::Border Patrol checkpoint on OpenStreetMap but not in the CSV: {state} {u}")
    for r in open_rows:
        if r["id"] in best:
            off, lat, lon, h = best[r["id"]]
            print(f"{r['id']:16} {r['road']:18} {lat:.5f},{lon:.5f} heading {h:3.0f} ({r['dir']}), {off:.0f} m from the listed spot")
    if bad:
        sys.exit(f"Not on their road, or going the wrong way: {', '.join(bad)}")
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(document(open_rows, best, time.strftime("%Y-%m-%d", time.gmtime())), f, separators=(",", ":"))
    print(f"{len(open_rows)} checkpoints")


if __name__ == "__main__":
    main()
