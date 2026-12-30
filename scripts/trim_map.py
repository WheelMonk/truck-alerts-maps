#!/usr/bin/env python3
"""Trims a state's basemap (map.pmtiles) to the state itself.

The basemap is cut from Protomaps' world map by the state's box, and a box holds a lot of the neighbors: about
40% of Virginia's map and 70% of Michigan's. This keeps every tile of the zoomed-out map (up to zoom 10), so the
box still has its towns and main roads, and the detailed tiles (zoom 11 and up) only where they touch the state or
the 10 miles around it. The app switches to the next state's map a couple of miles past the line, if it's downloaded.

    trim_map.py --state virginia --map map.pmtiles --out trimmed.pmtiles

Outlines are in state-outlines.txt, the app's own copy (tacoma-obd app/src/main/assets/legal), so the map and the app
agree on where a state ends. Needs numpy, shapely and pmtiles.
"""
import argparse
import math
import os

import numpy as np
import shapely
from pmtiles.reader import MmapSource, Reader
from pmtiles.tile import deserialize_directory, tileid_to_zxy
from pmtiles.writer import Writer

WHOLE_BOX_ZOOM = 10  # up to here the whole box stays
MARGIN_MILES = 10
MILES_PER_DEGREE = 69.0
OUTLINES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "state-outlines.txt")


def read_outline(path, slug):
    """The state as a shapely geometry (lon, lat). 'S slug Name' starts a state, 'R lat,lon ...' is one ring; holes are
    filled, which only ever keeps more."""
    rings, on = [], False
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.startswith("S "):
                on = line.split()[1] == slug
            elif line.startswith("R ") and on:
                rings.append([tuple(map(float, reversed(p.split(",")))) for p in line.split()[1:]])
    if not rings:
        raise SystemExit(f"No outline for {slug} in {path}")
    return shapely.union_all([shapely.make_valid(shapely.Polygon(r)) for r in rings])


def with_margin(shape, miles):
    """[shape] grown by [miles]. A degree of longitude gets shorter to the north, so each part is stretched for its own
    middle: Alaska is too tall for one figure."""
    grown = []
    for part in shapely.get_parts(shape):
        south, north = part.bounds[1], part.bounds[3]
        k = math.cos(math.radians(max(abs(south), abs(north))))  # the end where degrees are shortest: never too little
        flat = shapely.transform(part, lambda c: c * [k, 1.0])
        flat = shapely.buffer(flat, miles / MILES_PER_DEGREE, quad_segs=8)
        grown.append(shapely.transform(flat, lambda c: c / [k, 1.0]))
    return shapely.union_all(grown)


def tile_boxes(z, x, y):
    n = 2.0 ** z

    def lat(row):
        return np.degrees(np.arctan(np.sinh(np.pi * (1 - 2 * row / n))))

    return shapely.box(x / n * 360 - 180, lat(y + 1), (x + 1) / n * 360 - 180, lat(y))


def entries_of(source, header):
    """Every tile entry, in the file's order (by tile number)."""
    def walk(offset, length):
        for e in deserialize_directory(source(offset, length)):
            if e.run_length == 0:
                yield from walk(header["leaf_directory_offset"] + e.offset, e.length)
            else:
                yield e
    yield from walk(header["root_offset"], header["root_length"])


def trim(src, dst, area):
    """Writes the trimmed map; returns how many tiles there were and how many are left."""
    shapely.prepare(area)
    with open(src, "rb") as f, open(dst, "wb") as out:
        source = MmapSource(f)
        reader = Reader(source)
        header, metadata = reader.header(), reader.metadata()
        entries = list(entries_of(source, header))
        # An entry can stand for a run of equal tiles (open water), each somewhere else.
        ids = [(e.tile_id + i, k) for k, e in enumerate(entries) for i in range(e.run_length)]
        z, x, y = np.array([tileid_to_zxy(t) for t, _ in ids]).T
        keep = (z <= WHOLE_BOX_ZOOM) | shapely.intersects(area, tile_boxes(z, x, y))
        writer = Writer(out)
        for (tile_id, k), kept in zip(ids, keep):
            if kept:
                e = entries[k]
                writer.write_tile(tile_id, source(header["tile_data_offset"] + e.offset, e.length))
        writer.finalize(header, metadata)
    return len(ids), int(keep.sum())


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--state", required=True)
    ap.add_argument("--map", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--outlines", default=OUTLINES)
    a = ap.parse_args()
    before, after = trim(a.map, a.out, with_margin(read_outline(a.outlines, a.state), MARGIN_MILES))
    size = [os.path.getsize(p) >> 20 for p in (a.map, a.out)]
    print(f"{a.state}: {before} tiles to {after}, {size[0]} MB to {size[1]} MB")


if __name__ == "__main__":
    main()
