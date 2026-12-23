#!/usr/bin/env python3
"""Checks for build_oilfield.py on made-up sites: python3 scripts/test_build_oilfield.py (needs numpy)"""
import numpy as np

import build_oilfield as b

rng = np.random.default_rng(1)


def squares(lat, lon):
    return (np.floor((np.asarray(lat) + 90) * b.PER_DEG).astype(int) * b.COLS
            + np.floor((np.asarray(lon) + 180) * b.PER_DEG).astype(int))


# Against a slow, plain check: random wells of random size, and random squares.
lat, lon, boe = rng.uniform(31.9, 32.1, 300), rng.uniform(-102.1, -101.9, 300), rng.exponential(20, 300)
zone = b.covered(lat, lon, 1.25, boe, 100)
at = squares(rng.uniform(31.85, 32.15, 3000), rng.uniform(-102.15, -101.85, 3000))
mid_lat, mid_lon = (at // b.COLS + 0.5) / b.PER_DEG - 90, (at % b.COLS + 0.5) / b.PER_DEG - 180
near = np.hypot((mid_lat[:, None] - lat) * 69, (mid_lon[:, None] - lon) * 69 * np.cos(np.radians(lat))) <= 1.25
want = (near * boe).sum(1) >= 100
assert 0.1 < want.mean() < 0.9
assert (b.inside(zone, at) == want).all()

# A state with a hole, clipping a flare on its east edge.
ring = [(-103, 31), (-102, 31), (-102, 33), (-103, 33), (-103, 31)]
hole = [(-102.6, 31.9), (-102.4, 31.9), (-102.4, 32.1), (-102.6, 32.1), (-102.6, 31.9)]
state = b.state_cover([ring, hole])
assert list(b.inside(state, squares([32, 32, 32, 33.01], [-102.7, -102.5, -101.99, -102.7]))) == [True, False, False, False]

none = (np.array([], int), np.array([], int))
flare = b.covered([32], [-102.0], 3)
plant = b.covered([32], [-102.0], 1.25)
s, e, k = b.combine({b.WELLS: none, b.FLARES: flare, b.PLANTS: plant}, state)
assert (s // b.COLS == (e - 1) // b.COLS).all()
assert e.max() % b.COLS <= 78 * b.PER_DEG  # nothing east of the state


def kind(lat, lon):
    q = squares([lat], [lon])[0]
    hit = (s <= q) & (q < e)
    return int(k[hit][0]) if hit.any() else 0


assert kind(32.0, -102.003) == b.FLARES + b.PLANTS
assert kind(32.0, -102.04) == b.FLARES  # 2.3 miles
assert kind(32.0, -102.06) == 0  # 3.5 miles
assert kind(32.0, -101.997) == 0  # over the line

# The text reads back to the same runs.
lines = b.text(s, e, k, "2026-11-24").splitlines()
assert lines[0] == "oilfield-air 1 200 2026-11-24" and lines[-1] == "end"
back = []
for line in lines[1:-1]:
    row, *parts = line.split(" ")
    col = 0
    for part in parts:
        gap, length, kinds = map(int, part.split(","))
        col += gap
        back.append((int(row) * b.COLS + col, int(row) * b.COLS + col + length, kinds))
        col += length
assert back == list(zip(s.tolist(), e.tolist(), k.tolist()))

# A state with nothing gets a file with nothing in it.
assert b.text(*b.combine({b.WELLS: none}, state), "d").splitlines() == ["oilfield-air 1 200 d", "end"]
# States without production figures: the state's total is shared out over its producing oil and gas wells.
rows = [("VA", "NON-ACTIVE WELL", "UNKNOWN WELL")] * 2 + [
    ("IL", "PRODUCING WELL", "OIL"), ("IL", "PRODUCING WELL", "GAS"), ("IL", "PRODUCING WELL", "GAS STORAGE"),
    ("IL", "NON-ACTIVE WELL", "OIL"), ("IN", "PRODUCING WELL", "OIL"), ("IN", "PRODUCING WELL", "OIL INJECTION")]
state, status, prod = (np.array(c, object) for c in zip(*rows))
wells, counted = b.spread(np.arange(8.0), -np.arange(8.0), state, status, prod)
assert counted == {"VIRGINIA": 2, "ILLINOIS": 2, "INDIANA": 1}
share = dict(zip(wells[:, 0], wells[:, 2]))
assert sorted(share) == [0, 1, 2, 3, 6]
assert abs(share[0] + share[1] - b.EIA_TOTALS["VA"][1] * 1000 / 6 / 365) < 1e-6
assert abs(share[2] - b.EIA_TOTALS["IL"][0] / 365) < 1e-6
print("ok")
