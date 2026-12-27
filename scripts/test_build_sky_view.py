#!/usr/bin/env python3
"""Checks for build_sky_view.py on made-up trees and hills: python3 scripts/test_build_sky_view.py (needs numpy)"""
import os
import struct
import tempfile
import zlib

import numpy as np

import build_sky_view as b

LAT, LON = 38.0, -79.0
X, Y = (int(v) for v in b.world_px(np.array(LON), np.array(LAT)))
X0, Y0 = X - 50, Y - 50


def share(trees, ground=None):
    return float(b.look_up(np.array([LON]), np.array([LAT]), trees, X0, Y0, ground)[0])


flat = np.zeros((100, 100), dtype=np.uint8)
assert share(flat) == 0
# Deep forest right over the road blocks nearly everything; knee-high brush nothing.
assert share(np.full((100, 100), 25, dtype=np.uint8)) > 0.9
assert share(np.full((100, 100), 2, dtype=np.uint8)) == 0
# A 20 m tree line about 45 m away on both sides stays below 35 degrees (needs 28 m or closer).
far = flat.copy(); far[:, :44] = 20; far[:, 57:] = 20
assert share(far) == 0
near = flat.copy(); near[:, :49] = 20; near[:, 52:] = 20
assert 0.1 < share(near) < 0.8
# The same trees close to the road block part of it; on one side only, less.
one = flat.copy(); one[:, :49] = 20
assert 0.3 < share(one) / share(near) < 0.8
# No tree data at the road: unknown, not clear.
assert np.isnan(share(np.full((100, 100), 255, dtype=np.uint8)))


class Canyon:
    """Walls 45 degrees up on both sides (north and south) of an east-west road."""
    def at(self, lat, lon):
        return np.abs(lat - LAT) * 111320.0


assert 0.1 < share(flat, Canyon()) < 0.6

# The most important road wins its square, points without data are ignored, steps are 5%.
grid = b.fill_block(np.array([3, 3, 3, 9]), np.array([4, 4, 4, 9]), np.array([0, 0, 11, 2], dtype=np.uint8), np.array([0.1, 0.2, 1.0, np.nan]))
assert grid[3, 4] == 3 and grid[9, 9] == b.NONE and (grid != b.NONE).sum() == 1

# Points along a road are 40 m apart, and a tiny road still gets one.
x, y = b.points_on([(LON, LAT), (LON, LAT + 0.01)])
assert len(y) == 28 and abs((y[1] - y[0]) * 111320 - 40) < 0.1
assert len(b.points_on([(LON, LAT), (LON, LAT + 0.0001)])[0]) == 1

# File layout.
with tempfile.TemporaryDirectory() as d:
    p = os.path.join(d, "s.bin")
    b.write_file(p, [(513, 404, zlib.compress(b"b")), (512, 404, zlib.compress(b"a"))])
    raw = open(p, "rb").read()
    assert raw[:8] == b"SKYVIEW1" and struct.unpack(">iii", raw[8:20]) == (1000, 250, 2)
    r, c, at, n = struct.unpack(">iiii", raw[20:36])
    assert (r, c) == (512, 404) and zlib.decompress(raw[at:at + n]) == b"a"
print("ok")
