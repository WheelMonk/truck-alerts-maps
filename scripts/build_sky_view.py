#!/usr/bin/env python3
"""Builds sky_view.bin: how much of the sky trees and hills block over each road, for the app's Starlink forecast.

A Starlink dish lying flat on a roof talks to satellites inside a cone 110 degrees wide (Starlink's figure for the
Standard and Mini dishes), so it needs the sky above about 35 degrees over the horizon. There are thousands of satellites,
so in the US what cuts a moving dish off is something in the way: mostly trees beside the road. This works out, for every
stretch of road, what share of that cone is blocked.

Sources:
  - Tree height every ~10 m (the tallest 5% in each square): CHMv2 by Meta and the World Resources Institute, AWS Open
    Data, CC BY 4.0 (https://registry.opendata.aws/dataforgood-fb-forestsv2/). Read over the network, only the parts needed.
  - Ground height every ~90 m: the state's own elevation.zip (scripts/build_elevation.py).
  - Roads: OpenStreetMap, exported by osmium as GeoJSON lines.
Not in it: buildings, bridges and signs overhead (about a second each), and tunnels (the app knows those from the route).

How: a point every 40 m of road looks out in 16 directions. In each one, the highest angle that trees (to 60 m away) or
ground (to 3 km) reach above the dish says how much of that slice of the cone is gone. Checked on 2,229 road points in
Virginia against the same sum on the 1 m tree height map: correlation 0.95, off by 8 points on average.

File format (big-endian; the app's SkyViewFile reads it):
    b"SKYVIEW1"
    i32 squares per degree (1000), i32 squares per block side (250), i32 block count
    per block: i32 row, i32 column (block numbers from 90 S, 180 W), i32 offset from the start of the file, i32 length
    each block: zlib-compressed bytes, one per square, rows south to north, columns west to east:
        0-20 = share of the sky cone blocked in steps of 5%, 255 = no road (or no tree data) there
A square several roads cross holds the most important one.

Usage:
    build_sky_view.py --roads roads.geojsonseq --elevation elevation.zip --out sky_view.bin
Needs: pip install numpy rasterio
"""
import argparse
import json
import math
import os
import struct
import sys
import time
import zipfile
import zlib
from concurrent.futures import ProcessPoolExecutor

import numpy as np

TREES = "/vsicurl/https://dataforgood-fb-data.s3.amazonaws.com/forests/v2/global/dinov3_global_chm_v2_ml3_10m_p95/chm/{}.tif"
TREE_LEVEL = 7           # one file per web mercator tile at this level
TREE_TILE = 32768        # squares per side in each
WORLD = TREE_TILE << TREE_LEVEL
EARTH_M = 40075016.68557849
NO_TREES_NORTH_OF = 68.5  # the tree model reports a false ~10 m over arctic ground and ice

PER_DEG = 1000
BLOCK = 250
NONE = 255

STEP_M = 40.0
DISH_M = 2.0             # dish height above the road
LOWEST = math.radians(35)
DIRECTIONS = 16
TREE_DIST = np.arange(5.0, 61.0, 5.0)
HILL_DIST = np.array([100, 200, 300, 400, 550, 700, 900, 1200, 1600, 2200, 3000], dtype=float)

# Most important first. Service roads (driveways, parking lots) are left out.
CLASSES = ["motorway", "trunk", "primary", "secondary", "tertiary", "motorway_link", "trunk_link", "primary_link",
           "secondary_link", "tertiary_link", "unclassified", "residential", "living_street", "track"]
RANK = {c: i for i, c in enumerate(CLASSES)}


# ---------------------------------------------------------------- roads

def points_on(coords):
    """Points every STEP_M along a line of (lon, lat), starting half a step in; the middle of a shorter line."""
    lon = np.array([c[0] for c in coords], dtype=float)
    lat = np.array([c[1] for c in coords], dtype=float)
    k = 111320.0
    seg = np.hypot(np.diff(lat) * k, np.diff(lon) * k * np.cos(np.radians((lat[1:] + lat[:-1]) / 2)))
    along = np.concatenate([[0.0], np.cumsum(seg)])
    total = along[-1]
    if total <= 0:
        return lon[:0], lat[:0]
    at = np.arange(STEP_M / 2, total, STEP_M) if total > STEP_M / 2 else np.array([total / 2])
    return np.interp(at, along, lon), np.interp(at, along, lat)


def read_roads(path):
    """(lon, lat, rank) arrays of points along every road in an osmium geojsonseq export."""
    lons, lats, ranks = [], [], []
    with open(path) as f:
        for line in f:
            line = line.strip("\x1e \n")
            if not line:
                continue
            d = json.loads(line)
            p, g = d.get("properties") or {}, d["geometry"]
            rank = RANK.get(p.get("highway"))
            if rank is None or g["type"] != "LineString" or p.get("tunnel", "no") not in ("no", "culvert"):
                continue
            x, y = points_on(g["coordinates"])
            lons.append(x)
            lats.append(y)
            ranks.append(np.full(len(x), rank, dtype=np.uint8))
    if not lons:
        sys.exit("no roads in " + path)
    return np.concatenate(lons), np.concatenate(lats), np.concatenate(ranks)


# ---------------------------------------------------------------- looking around

def bilinear(a, row, col):
    """Values of grid [a] at fractional [row], [col] (square centres at whole numbers), clamped to the edge."""
    row = np.clip(row, 0, a.shape[0] - 1.001)
    col = np.clip(col, 0, a.shape[1] - 1.001)
    r, c = row.astype(np.int32), col.astype(np.int32)
    fr, fc = (row - r).astype(np.float32), (col - c).astype(np.float32)
    return (a[r, c] * (1 - fc) + a[r, c + 1] * fc) * (1 - fr) + (a[r + 1, c] * (1 - fc) + a[r + 1, c + 1] * fc) * fr


def blocked_share(tan_up):
    """Share of the dish's cone blocked, from the steepest thing in each direction (tangent of its angle; points x directions)."""
    s = np.sin(np.arctan(np.maximum(tan_up, 0)))
    low = math.sin(LOWEST)
    return np.clip((s - low) / (1 - low), 0, 1).mean(axis=1)


def world_px(lon, lat):
    x = (lon + 180) / 360 * WORLD
    y = (1 - np.arcsinh(np.tan(np.radians(lat))) / math.pi) / 2 * WORLD
    return x, y


def tree_window(x0, y0, x1, y1, source=TREES):
    """Tree heights over world squares [x0, x1) x [y0, y1); 255 where the map has none."""
    import rasterio
    from rasterio.errors import RasterioIOError
    from rasterio.windows import Window
    out = np.full((y1 - y0, x1 - x0), NONE, dtype=np.uint8)
    for ty in range(y0 // TREE_TILE, (y1 - 1) // TREE_TILE + 1):
        for tx in range(x0 // TREE_TILE, (x1 - 1) // TREE_TILE + 1):
            key = "".join(str(((tx >> i) & 1) | (((ty >> i) & 1) << 1)) for i in range(TREE_LEVEL - 1, -1, -1))
            ax, ay = max(x0, tx * TREE_TILE), max(y0, ty * TREE_TILE)
            bx, by = min(x1, (tx + 1) * TREE_TILE), min(y1, (ty + 1) * TREE_TILE)
            win = Window(ax - tx * TREE_TILE, ay - ty * TREE_TILE, bx - ax, by - ay)
            for attempt in range(5):
                try:
                    with rasterio.open(source.format(key)) as d:
                        out[ay - y0:by - y0, ax - x0:bx - x0] = d.read(1, window=win)
                    break
                except RasterioIOError as e:
                    # Open sea has no file at all; anything else is worth another try, and never passed off as "no trees".
                    if "404" in str(e) or "does not exist" in str(e) or "No such file" in str(e):
                        break
                    if attempt == 4:
                        raise
                    time.sleep(5 * (attempt + 1))
    return out


def read_hgt(z, lat, lon):
    name = f"{'N' if lat >= 0 else 'S'}{abs(lat):02d}{'E' if lon >= 0 else 'W'}{abs(lon):03d}.hgt"
    if z is None or name not in z.namelist():
        return None
    a = np.frombuffer(z.read(name), dtype=">i2")
    n = int(round(math.sqrt(len(a))))
    a = a.reshape(n, n).astype(np.float32)
    return np.where(a < -1000, 0, a)


class Ground:
    """Ground heights around one block, from up to four 1-degree squares."""

    def __init__(self, z, south, west):
        self.z, self.tiles = z, {}
        self.south, self.west = south, west

    def at(self, lat, lon):
        out = np.full(lat.shape, np.nan, dtype=np.float32)
        s, w = np.floor(lat).astype(int), np.floor(lon).astype(int)
        for a, b in sorted(set(zip(s.ravel().tolist(), w.ravel().tolist()))):
            if (a, b) not in self.tiles:
                self.tiles[(a, b)] = read_hgt(self.z, a, b)
            t = self.tiles[(a, b)]
            if t is not None:
                m = (s == a) & (w == b)
                n = t.shape[0] - 1
                out[m] = bilinear(t, (a + 1 - lat[m]) * n, (lon[m] - b) * n)
        return out


def look_up(lon, lat, trees, x0, y0, ground):
    """Share of the cone blocked (0-1) at each point, NaN with no tree data there."""
    th = np.arange(DIRECTIONS) * 2 * math.pi / DIRECTIONS
    px, py = world_px(lon, lat)
    px, py = px - x0 - 0.5, py - y0 - 0.5  # square centres at whole numbers
    known = trees[np.clip(np.round(py).astype(int), 0, trees.shape[0] - 1), np.clip(np.round(px).astype(int), 0, trees.shape[1] - 1)] != NONE
    h = np.where(trees == NONE, 0, trees).astype(np.float32)
    per_m = WORLD / EARTH_M / np.cos(np.radians(lat))  # map squares per real metre here
    up = np.zeros((len(lon), DIRECTIONS), dtype=np.float32)
    for d in TREE_DIST:
        col = px[:, None] + np.sin(th) * d * per_m[:, None]
        row = py[:, None] - np.cos(th) * d * per_m[:, None]
        up = np.maximum(up, (bilinear(h, row, col) - DISH_M) / d)
    if ground is not None:
        here = ground.at(lat, lon)
        for d in HILL_DIST:
            la = lat[:, None] + np.cos(th) * d / 111320.0
            lo = lon[:, None] + np.sin(th) * d / (111320.0 * np.cos(np.radians(lat))[:, None])
            up = np.fmax(up, (ground.at(la, lo) - here[:, None] - DISH_M) / d)
    share = blocked_share(up)
    share[~known] = np.nan
    return share


# ---------------------------------------------------------------- blocks

def squares_of(lon, lat):
    return np.floor((lat + 90) * PER_DEG + 1e-9).astype(np.int64), np.floor((lon + 180) * PER_DEG + 1e-9).astype(np.int64)


def fill_block(row, col, rank, share):
    """BLOCK x BLOCK bytes: in each square, the average over the points of its most important road."""
    out = np.full((BLOCK, BLOCK), NONE, dtype=np.uint8)
    ok = ~np.isnan(share)
    row, col, rank, share = row[ok], col[ok], rank[ok], share[ok]
    if not len(row):
        return out
    cell = row * BLOCK + col
    best = np.full(BLOCK * BLOCK, 255, dtype=np.uint8)
    np.minimum.at(best, cell, rank)
    top = rank == best[cell]
    n = np.bincount(cell[top], minlength=BLOCK * BLOCK)
    total = np.bincount(cell[top], weights=share[top], minlength=BLOCK * BLOCK)
    have = n > 0
    out.ravel()[have] = np.round(total[have] / n[have] * 20).astype(np.uint8)
    return out


_zip = None


def _start(elevation):
    global _zip
    os.environ.update(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR", GDAL_HTTP_MAX_RETRY="5", GDAL_HTTP_RETRY_DELAY="3",
                      CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tif", GDAL_HTTP_MERGE_CONSECUTIVE_RANGES="YES", GDAL_CACHEMAX="128")
    _zip = zipfile.ZipFile(elevation) if elevation else None


def build_block(job):
    br, bc, lon, lat, rank = job
    px, py = world_px(lon, lat)
    margin = int(70 * WORLD / EARTH_M / math.cos(math.radians(min(80, np.abs(lat).max())))) + 2
    x0, x1 = int(px.min()) - margin, int(px.max()) + margin + 1
    y0, y1 = int(py.min()) - margin, int(py.max()) + margin + 1
    trees = tree_window(x0, y0, x1, y1)
    if lat.min() >= NO_TREES_NORTH_OF:
        trees[:] = 0
    ground = Ground(_zip, br, bc) if _zip else None
    share = np.concatenate([look_up(lon[i:i + 50000], lat[i:i + 50000], trees, x0, y0, ground) for i in range(0, len(lon), 50000)])
    r, c = squares_of(lon, lat)
    data = fill_block(r - br * BLOCK, c - bc * BLOCK, rank, share)
    known = ~np.isnan(share)
    return br, bc, zlib.compress(data.tobytes(), 9), len(share), int(known.sum()), \
        int((share[known] < 0.2).sum()), int((share[known] >= 0.6).sum())


def write_file(path, blocks):
    """blocks: (row, column, compressed bytes), any order."""
    blocks = sorted(blocks, key=lambda b: (b[0], b[1]))
    at = 8 + 12 + 16 * len(blocks)
    head = [b"SKYVIEW1", struct.pack(">iii", PER_DEG, BLOCK, len(blocks))]
    for r, c, data in blocks:
        head.append(struct.pack(">iiii", r, c, at, len(data)))
        at += len(data)
    with open(path, "wb") as f:
        f.write(b"".join(head) + b"".join(b[2] for b in blocks))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--roads", required=True)
    ap.add_argument("--elevation", help="the state's elevation.zip; without it, hills aren't counted")
    ap.add_argument("--out", required=True)
    ap.add_argument("--workers", type=int, default=os.cpu_count())
    a = ap.parse_args()
    t = time.time()
    lon, lat, rank = read_roads(a.roads)
    r, c = squares_of(lon, lat)
    key = (r // BLOCK) * 10000 + c // BLOCK
    order = np.argsort(key, kind="stable")
    key, lon, lat, rank = key[order], lon[order], lat[order], rank[order]
    keys, first = np.unique(key, return_index=True)
    edge = np.append(first, len(key))
    jobs = [(int(k // 10000), int(k % 10000), lon[i:j], lat[i:j], rank[i:j]) for k, i, j in zip(keys, edge[:-1], edge[1:])]
    print(f"{len(lon):,} road points in {len(jobs)} blocks ({time.time() - t:.0f} s)", flush=True)
    blocks, n, known, clear, shut = [], 0, 0, 0, 0
    with ProcessPoolExecutor(a.workers, initializer=_start, initargs=(a.elevation,)) as ex:
        for i, (br, bc, data, *k) in enumerate(ex.map(build_block, jobs), 1):
            blocks.append((br, bc, data))
            n, known, clear, shut = n + k[0], known + k[1], clear + k[2], shut + k[3]
            if i % 50 == 0:
                print(f"  {i} blocks ({time.time() - t:.0f} s)", flush=True)
    if known < 0.9 * n:
        sys.exit(f"tree heights cover only {known / n:.0%} of the road points")
    write_file(a.out, blocks)
    print(f"{os.path.getsize(a.out) / 1e6:.2f} MB, {time.time() - t:.0f} s. Of all roads: {clear / known:.0%} open sky (under 20% blocked), "
          f"{shut / known:.0%} mostly blocked (60% or more); no tree data for {1 - known / n:.1%}")


if __name__ == "__main__":
    main()
