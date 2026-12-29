#!/usr/bin/env python3
"""Builds terrain.pmtiles for one state: ground heights as map tiles, for the app's 3D map.

Source: the state's own elevation.zip (scripts/build_elevation.py: .hgt squares, about 90 m apart). The tiles are
lossless WebP, 512 x 512, in Terrarium encoding (height = red * 256 + green + blue / 256 - 32768) with whole-meter
heights, zoom 5 to 10 (9 for Alaska, whose file would be too big for a phone otherwise). Only tiles that touch the state are kept; ground without a square counts as sea level.

The state outline comes from the us-atlas package (US Census, public domain): states-10m.json.

This lives outside scripts/ because a push that touches scripts/ also starts a trial map build.

Usage: build_terrain_tiles.py --slug virginia --elevation elevation.zip --outlines states-10m.json --out terrain.pmtiles
Needs: numpy pillow pmtiles shapely
"""
import argparse
import io
import json
import math
import multiprocessing as mp
import re
import zipfile

import numpy as np
from PIL import Image
from pmtiles.tile import Compression, TileType, zxy_to_tileid
from pmtiles.writer import Writer
from shapely.geometry import Polygon, box
from shapely.ops import unary_union
from shapely.prepared import prep

SIZE = 512
MIN_ZOOM, MAX_ZOOM = 5, 10
COARSER = {"alaska": 9}
SQUARES = {}  # (lat, lon) of the south-west corner -> heights, north row first


def outline(path, slug):
    """The state's outline from a TopoJSON file, a little wider so its border roads are covered."""
    topo = json.load(open(path))
    (sx, sy), (tx, ty) = topo["transform"]["scale"], topo["transform"]["translate"]
    arcs = []
    for arc in topo["arcs"]:
        x = y = 0
        points = []
        for dx, dy in arc:
            x, y = x + dx, y + dy
            points.append((x * sx + tx, y * sy + ty))
        arcs.append(points)
    found = [g for g in topo["objects"]["states"]["geometries"] if g["properties"]["name"].lower().replace(" ", "-") == slug]
    if not found:
        raise SystemExit(f"No outline for {slug}")
    polygons = [found[0]["arcs"]] if found[0]["type"] == "Polygon" else found[0]["arcs"]
    rings = [[p for i in rings[0] for p in (arcs[i] if i >= 0 else arcs[~i][::-1])] for rings in polygons]
    return unary_union([Polygon(r).buffer(0) for r in rings]).buffer(0.02)


def corner(name):
    m = re.fullmatch(r"([NS])(\d\d)([EW])(\d{3})\.hgt", name)
    return m and (int(m[2]) * (1 if m[1] == "N" else -1), int(m[4]) * (1 if m[3] == "E" else -1))


def read_squares(path):
    squares = {}
    with zipfile.ZipFile(path) as z:
        for name in z.namelist():
            at = corner(name)
            if at:
                raw = z.read(name)
                side = math.isqrt(len(raw) // 2)
                squares[at] = np.frombuffer(raw, ">i2").reshape(side, side).astype(np.int16)
    return squares


def lon_at(x, zoom):
    return x / 2**zoom * 360 - 180


def lat_at(y, zoom):
    return np.degrees(np.arctan(np.sinh(math.pi * (1 - 2 * y / 2**zoom))))


def tiles_for(shape, zoom):
    n, touches = 2**zoom, prep(shape).intersects
    west, south, east, north = shape.bounds
    def row(lat):
        return int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n)
    return [(x, y) for x in range(int((west + 180) / 360 * n), int((east + 180) / 360 * n) + 1)
            for y in range(row(north), row(south) + 1)
            if touches(box(lon_at(x, zoom), lat_at(y + 1, zoom), lon_at(x + 1, zoom), lat_at(y, zoom)))]


def heights(tile):
    """The tile's heights in meters at its pixel centers, straight-line between the four nearest samples."""
    zoom, x, y = tile
    steps = (np.arange(SIZE) + 0.5) / SIZE
    lon, lat = lon_at(x + steps, zoom), lat_at(y + steps, zoom)
    out = np.zeros((SIZE, SIZE), np.float32)
    for a in np.unique(np.floor(lat)):
        rows = np.where(np.floor(lat) == a)[0]
        for o in np.unique(np.floor(lon)):
            g = SQUARES.get((int(a), int(o)))
            if g is None:
                continue
            cols = np.where(np.floor(lon) == o)[0]
            k = g.shape[0] - 1
            fy, fx = (1 - (lat[rows] - a)) * k, (lon[cols] - o) * k
            y0, x0 = np.minimum(fy.astype(int), k - 1), np.minimum(fx.astype(int), k - 1)
            wy, wx = (fy - y0)[:, None], (fx - x0)[None]
            def at(i, j):
                return g[np.ix_(y0 + i, x0 + j)].astype(np.float32)
            out[np.ix_(rows, cols)] = (at(0, 0) * (1 - wx) + at(0, 1) * wx) * (1 - wy) + (at(1, 0) * (1 - wx) + at(1, 1) * wx) * wy
    return out


def encode(h):
    v = np.rint(np.maximum(h, -500)).astype(np.int32) + 32768
    b = io.BytesIO()
    Image.fromarray(np.stack([v >> 8, v & 255, np.zeros_like(v)], -1).astype(np.uint8)).save(b, "WEBP", lossless=True, method=4, quality=75)
    return b.getvalue()


def build(tile):
    return encode(heights(tile))


def main():
    ap = argparse.ArgumentParser()
    for name in ("slug", "elevation", "outlines", "out"):
        ap.add_argument(f"--{name}", required=True)
    args = ap.parse_args()
    shape = outline(args.outlines, args.slug)
    SQUARES.update(read_squares(args.elevation))
    max_zoom = COARSER.get(args.slug, MAX_ZOOM)
    tiles = [(z, x, y) for z in range(MIN_ZOOM, max_zoom + 1) for x, y in tiles_for(shape, z)]
    tiles.sort(key=lambda t: zxy_to_tileid(*t))
    west, south, east, north = shape.bounds
    with open(args.out, "wb") as f, mp.get_context("fork").Pool() as pool:
        w = Writer(f)
        for t, data in zip(tiles, pool.imap(build, tiles, chunksize=4)):
            w.write_tile(zxy_to_tileid(*t), data)
        w.finalize({
            "tile_type": TileType.WEBP, "tile_compression": Compression.NONE, "min_zoom": MIN_ZOOM, "max_zoom": max_zoom,
            "min_lon_e7": int(west * 1e7), "min_lat_e7": int(south * 1e7), "max_lon_e7": int(east * 1e7), "max_lat_e7": int(north * 1e7),
            "center_zoom": 8, "center_lon_e7": int((west + east) / 2 * 1e7), "center_lat_e7": int((south + north) / 2 * 1e7),
        }, {"encoding": "terrarium", "attribution": "Terrain Tiles by Mapzen/AWS, from SRTM and USGS 3DEP"})
    print(f"{args.slug}: {len(tiles)} tiles from {len(SQUARES)} squares")


if __name__ == "__main__":
    main()
