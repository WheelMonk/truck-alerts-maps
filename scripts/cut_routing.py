#!/usr/bin/env python3
"""Cuts one nationwide Valhalla routing graph into a piece per state.

Every state's piece comes from the same graph, so the pieces fit together: the app joins the
pieces of the states it has downloaded and routes across state lines. A piece holds every routing
tile (all three road levels) that touches the state's Geofabrik boundary (.poly), plus a small
margin, so roads just over the line are there too.

    cut_routing.py --tiles graph/ --polys polys/ --out cut/ --states virginia,maryland

writes cut/<slug>/ with hard links to the tiles (no copying; the same tile can be in several
states), ready for valhalla_build_extract. Prints the tile count and size per state.
Python standard library only.

Valhalla tile paths look like 2/000/732/544.gph: the road level, then the tile number split into
groups of three digits. Level 0 tiles are 4 degrees square (motorways), level 1 are 1 degree
(main roads), level 2 are 0.25 degrees (everything else).
"""
import argparse
import os
import sys

TILE_DEGREES = {0: 4.0, 1: 1.0, 2: 0.25}
MARGIN = 0.05  # degrees, about 5 km


def tile_bounds(level, tile_id):
    size = TILE_DEGREES[level]
    cols = int(360 / size)
    row, col = divmod(tile_id, cols)
    west, south = -180 + col * size, -90 + row * size
    return west, south, west + size, south + size


def parse_tile_path(rel):
    """'2/000/732/544.gph' -> (2, 732544), or None for anything that isn't a road tile."""
    parts = rel.replace(os.sep, "/").split("/")
    if len(parts) < 2 or not parts[-1].endswith(".gph"):
        return None
    try:
        level = int(parts[0])
        digits = "".join(parts[1:-1]) + parts[-1][:-4]
        if level not in TILE_DEGREES or not digits.isdigit():
            return None
        return level, int(digits)
    except ValueError:
        return None


def read_poly(path):
    """Osmosis .poly file -> list of (ring, is_hole); ring = [(lon, lat), ...]."""
    rings, ring, hole = [], None, False
    with open(path) as f:
        lines = [l.strip() for l in f if l.strip()]
    for line in lines[1:]:
        if ring is None:
            if line == "END":
                break
            hole, ring = line.startswith("!"), []
        elif line == "END":
            rings.append((ring, hole))
            ring = None
        else:
            lon, lat = line.split()[:2]
            ring.append((float(lon), float(lat)))
    return rings


def in_ring(x, y, ring):
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def in_poly(x, y, rings):
    return any(in_ring(x, y, r) for r, hole in rings if not hole) and not any(in_ring(x, y, r) for r, hole in rings if hole)


def touches(bounds, rings, vertices):
    """True when the tile (grown by MARGIN) touches the state: a boundary point falls in it, or a
    sample point of it falls in the state (a tile wholly inside the state has no boundary point)."""
    w, s, e, n = bounds[0] - MARGIN, bounds[1] - MARGIN, bounds[2] + MARGIN, bounds[3] + MARGIN
    if any(w <= x <= e and s <= y <= n for x, y in vertices):
        return True
    steps = 4
    for i in range(steps + 1):
        for j in range(steps + 1):
            if in_poly(w + (e - w) * i / steps, s + (n - s) * j / steps, rings):
                return True
    return False


def densify(rings, step=0.02):
    """Boundary points no more than `step` degrees apart, so a long straight border still lands in
    every tile it crosses."""
    out = []
    for ring, _ in rings:
        for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]):
            n = max(1, int(max(abs(x2 - x1), abs(y2 - y1)) / step))
            out.extend((x1 + (x2 - x1) * k / n, y1 + (y2 - y1) * k / n) for k in range(n))
    return out


def list_tiles(root):
    tiles = []
    for dirpath, _, files in os.walk(root):
        for name in files:
            rel = os.path.relpath(os.path.join(dirpath, name), root)
            parsed = parse_tile_path(rel)
            if parsed:
                tiles.append((rel, parsed[0], parsed[1], tile_bounds(*parsed)))
    return tiles


def cut(tiles, root, rings, out_dir):
    vertices = densify(rings)
    xs, ys = [p[0] for p in vertices], [p[1] for p in vertices]
    box = (min(xs) - 4.1, min(ys) - 4.1, max(xs) + 4.1, max(ys) + 4.1)
    count = size = 0
    for rel, level, _, b in tiles:
        if b[2] < box[0] or b[0] > box[2] or b[3] < box[1] or b[1] > box[3]:
            continue
        if not touches(b, rings, vertices):
            continue
        dest = os.path.join(out_dir, rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if not os.path.exists(dest):
            os.link(os.path.join(root, rel), dest)
        count += 1
        size += os.path.getsize(dest)
    return count, size


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tiles", required=True, help="nationwide Valhalla tile folder")
    ap.add_argument("--polys", required=True, help="folder of <slug>.poly boundary files")
    ap.add_argument("--out", required=True)
    ap.add_argument("--states", required=True, help="slugs separated by commas")
    args = ap.parse_args()

    tiles = list_tiles(args.tiles)
    print(f"{len(tiles)} tiles in the nationwide graph")
    failed = False
    for slug in [s for s in args.states.replace(" ", "").split(",") if s]:
        poly = os.path.join(args.polys, slug + ".poly")
        if not os.path.exists(poly):
            print(f"{slug}: no boundary file", file=sys.stderr)
            failed = True
            continue
        count, size = cut(tiles, args.tiles, read_poly(poly), os.path.join(args.out, slug))
        print(f"{slug}: {count} tiles, {size >> 20} MB")
        if count == 0:
            failed = True
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
