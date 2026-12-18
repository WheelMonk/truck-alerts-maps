#!/usr/bin/env python3
"""Builds elevation.zip for one state's map pack: ground height for the app's route elevation report.

Source: the Terrain Tiles "skadi" set on AWS Open Data (https://registry.opendata.aws/terrain-tiles/),
1 x 1 degree SRTM-style .hgt tiles at 1 arc-second, made from SRTM, USGS 3DEP (NED) and others
(public domain US government data; attribution: "Terrain Tiles by Mapzen/AWS, from SRTM and USGS 3DEP").

Each tile is thinned to 3 arc-seconds (1201 x 1201 heights, about 90 m apart, every third sample, so the
grid points stay exactly on the original ones), which is plenty for hills a truck feels. States with
very many tiles (Alaska) get 6 arc-seconds (601 x 601) so the file stays a sensible size.

Output: a zip with one standard .hgt file per tile, named like N37W080.hgt (the name is the tile's
south-west corner): big-endian signed 16-bit meters, rows north to south, columns west to east,
first and last row/column shared with the neighbors. Tiles that are all sea are left out.

Usage:
  build_elevation.py --poly virginia.poly --out elevation.zip
  build_elevation.py --bbox -83.7,36.5,-75.2,39.5 --out elevation.zip
  build_elevation.py --bbox ... --tiles-from DIR --out ...   (use .hgt.gz files already in DIR, for tests)
"""
import argparse
import concurrent.futures as cf
import gzip
import math
import os
import sys
import time
import urllib.error
import urllib.request
import zipfile

import numpy as np

URL = "https://elevation-tiles-prod.s3.amazonaws.com/skadi/{ns}/{name}.hgt.gz"
FULL = 3601
BIG_STATE_TILES = 250  # more tiles than this -> 6 arc-second heights


def tile_name(lat, lon):
    return f"{'N' if lat >= 0 else 'S'}{abs(lat):02d}{'E' if lon >= 0 else 'W'}{abs(lon):03d}"


def read_poly(path):
    """Geofabrik .poly: outer rings (and '!' holes, ignored here). Returns a list of [(lon, lat), ...]."""
    rings, ring, hole = [], None, False
    with open(path) as f:
        lines = [l.strip() for l in f if l.strip()]
    for line in lines[1:]:
        if ring is None:
            if line == "END":
                break
            ring, hole = [], line.startswith("!")
        elif line == "END":
            if not hole and len(ring) > 2:
                rings.append(ring)
            ring = None
        else:
            x, y = line.split()[:2]
            ring.append((float(x), float(y)))
    return rings


def inside(rings, x, y):
    hit = False
    for r in rings:
        j = len(r) - 1
        for i in range(len(r)):
            xi, yi = r[i]
            xj, yj = r[j]
            if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
                hit = not hit
            j = i
    return hit


def tiles_for_poly(rings, pad=0.05):
    """1-degree tiles the outline touches (with a small margin, so roads right on the line are covered)."""
    xs = [p[0] for r in rings for p in r]
    ys = [p[1] for r in rings for p in r]
    out = set()
    for lat in range(math.floor(min(ys) - pad), math.floor(max(ys) + pad) + 1):
        for lon in range(math.floor(min(xs) - pad), math.floor(max(xs) + pad) + 1):
            x0, y0, x1, y1 = lon - pad, lat - pad, lon + 1 + pad, lat + 1 + pad
            if any(x0 <= x <= x1 and y0 <= y <= y1 for x, y in zip(xs, ys)):
                out.add((lat, lon))
                continue
            probes = [(lon + fx, lat + fy) for fx in (0, 0.25, 0.5, 0.75, 1) for fy in (0, 0.25, 0.5, 0.75, 1)]
            if any(inside(rings, x, y) for x, y in probes):
                out.add((lat, lon))
    return sorted(out)


def tiles_for_bbox(bbox):
    w, s, e, n = bbox
    return [(lat, lon) for lat in range(math.floor(s), math.ceil(n)) for lon in range(math.floor(w), math.ceil(e))]


def fetch(lat, lon, tiles_from=None):
    """The tile's 1 arc-second heights (3601 x 3601), or None where there is no tile (open sea)."""
    name = tile_name(lat, lon)
    if tiles_from:
        p = os.path.join(tiles_from, f"{name}.hgt.gz")
        return np.frombuffer(gzip.open(p).read(), ">i2").reshape(FULL, FULL) if os.path.exists(p) else None
    url = URL.format(ns=name[:3], name=name)
    for attempt in range(6):
        try:
            with urllib.request.urlopen(url, timeout=120) as r:
                data = gzip.decompress(r.read())
            return np.frombuffer(data, ">i2").reshape(FULL, FULL)
        except urllib.error.HTTPError as e:
            if e.code in (403, 404):
                return None  # no tile: all sea
            err = e
        except Exception as e:  # dropped connection, bad gzip: try again
            err = e
        time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"{name}: {err}")


def thin(a, step):
    t = a[::step, ::step].copy()
    t[t == -32768] = 0  # voids (rare in this set) count as sea level rather than a 32 km hole
    return t


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--poly")
    g.add_argument("--bbox", help="west,south,east,north")
    ap.add_argument("--out", required=True)
    ap.add_argument("--tiles-from")
    args = ap.parse_args()

    tiles = tiles_for_poly(read_poly(args.poly)) if args.poly else tiles_for_bbox([float(v) for v in args.bbox.split(",")])
    step = 3 if len(tiles) <= BIG_STATE_TILES else 6
    print(f"{len(tiles)} tiles, {step} arc-second heights")

    kept = 0
    tmp = args.out + ".tmp"
    # A full tile is 26 MB in memory, so only a few are downloaded at a time and each is dropped once
    # written (Alaska has about a thousand).
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z, cf.ThreadPoolExecutor(8) as pool:
        for i in range(0, len(tiles), 16):
            batch = tiles[i:i + 16]
            for (lat, lon), a in zip(batch, pool.map(lambda t: fetch(t[0], t[1], args.tiles_from), batch)):
                if a is None:
                    continue
                t = thin(a, step)
                del a
                if not t.any():
                    continue  # all sea
                z.writestr(f"{tile_name(lat, lon)}.hgt", t.astype(">i2").tobytes())
                kept += 1
    if kept == 0:
        os.remove(tmp)
        sys.exit("No elevation tiles found")
    os.replace(tmp, args.out)
    print(f"{kept} tiles written to {args.out} ({os.path.getsize(args.out) / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
