#!/usr/bin/env python3
"""Checks for build_speed_limits.py on made-up roads: python3 scripts/test_build_speed_limits.py (needs numpy, shapely)"""
import os
import struct
import tempfile

import build_speed_limits as b
from build_speed_limits import Limit, Road

LAT, LON = 38.0, -85.0
M_LAT, M_LON = 1 / 111195, 1 / (111195 * 0.788)


def line(x0, y0, x1, y1, n=10):
    """A straight line between two spots given in meters east and north of (LAT, LON)."""
    return [(LON + (x0 + (x1 - x0) * i / n) * M_LON, LAT + (y0 + (y1 - y0) * i / n) * M_LAT) for i in range(n + 1)]


def limits_for(roads, limits, use=range(1, 7)):
    smp, best = b.match(roads, limits)
    return b.way_limits(roads, limits, smp, best, set(use))


# Names of routes.
assert b.ref_keys({"I 64", "KY 206", "US 60 Business", "FM 1960", "SR-7"}) == {("I", 64), ("ST", 206), ("US", 60), ("ST", 1960), ("ST", 7)}
assert b.ref_keys({"Old Mill Road"}) == set()
assert [b.osm_mph(k) for k in (0, 56, 88, 89, 105, 113, 255)] == [0, 35, 55, 55, 65, 70, 0]

# A road beside its HPMS line gets the limit.
road = Road(1, 3, 0, {"KY 206"}, line(0, 0, 2000, 0))
fed = Limit(55, 4, ("ST", 206), line(0, 10, 2000, 10))
assert limits_for([road], [fed]) == {1: 55}
# One that OpenStreetMap has a limit for is in the file only when the state says something else.
assert limits_for([road._replace(mph=89)], [fed]) == {}
assert limits_for([road._replace(mph=72)], [fed]) == {1: 55}
assert limits_for([road._replace(mph=72)], [fed], use=(1, 2, 3)) == {}
# A cross street, a road 60 m away and a road with another number don't get it.
assert limits_for([Road(2, 5, 0, set(), line(1000, -500, 1000, 500))], [fed]) == {}
assert limits_for([Road(2, 5, 0, set(), line(0, 80, 2000, 80))], [fed]) == {}
assert limits_for([road._replace(refs={"KY 99"})], [fed]) == {}
# The far side of a divided road, 40 m off, gets it by its number; an unnumbered road there doesn't.
assert limits_for([road._replace(shape=line(0, -30, 2000, -30))], [fed]) == {1: 55}
assert limits_for([road._replace(shape=line(0, -30, 2000, -30), refs=set())], [fed]) == {}
# An interstate's limit stays off the frontage road beside it.
i64 = Limit(70, 1, ("I", 64), line(0, 0, 2000, 0))
assert limits_for([Road(3, 3, 0, set(), line(0, 15, 2000, 15))], [i64]) == {}
assert limits_for([Road(3, 0, 0, {"I 64"}, line(0, 15, 2000, 15))], [i64]) == {3: 70}
# The nearest section wins, also when it's one without a limit: a neighbor's isn't borrowed.
none = Limit(0, 5, None, line(0, 1, 2000, 1))
near = Limit(45, 5, None, line(0, 14, 2000, 14))
assert limits_for([Road(4, 5, 0, set(), line(0, 0, 2000, 0))], [none, near]) == {}
# A class that isn't trusted isn't used.
assert limits_for([road], [fed], use=(1, 2, 3)) == {}
# A limit that changes along the way keeps the points; so does one known for half the way only.
a, c = Limit(55, 4, ("ST", 206), line(0, 5, 1000, 5)), Limit(35, 4, ("ST", 206), line(1000, 5, 2000, 5))
got = limits_for([road], [a, c])[1]
assert {m for _, _, m in got} == {55, 35} and all((m == 55) == (lo < LON + 1000 * M_LON) for _, lo, m in got)
assert {m for _, _, m in limits_for([road], [a])[1]} == {55, 0}
# ... and where they agree on part of it, only the rest is in doubt. A short stretch at the end isn't.
assert {m for _, _, m in limits_for([road._replace(mph=89)], [a, c])[1]} == {0, 35}
a, c = Limit(55, 4, ("ST", 206), line(0, 5, 1900, 5)), Limit(35, 4, ("ST", 206), line(1900, 5, 2000, 5))
assert limits_for([road._replace(mph=89)], [a, c]) == {}

# Trust: by class with enough miles, else by the whole state.
assert b.trusted({1: [99, 100], 3: [70, 100], 4: [90, 100], 6: [0, 1]}) == {1, 4, 6}
assert b.trusted({1: [50, 100], 6: [1, 1]}) == set()
assert b.trusted({1: [0, 0], 6: [1, 1]}) == set()
smp, best = b.match([road._replace(mph=89), Road(5, 3, 56, {"KY 206"}, line(0, 12, 2000, 12))], [fed])
good, seen = b.agreement([road._replace(mph=89), Road(5, 3, 56, set(), [])], [fed], smp, best)[4]
assert abs(good / seen - 0.5) < 0.02

# The road list keeps to the squares HPMS covers.
assert b.nearby([road, Road(6, 3, 0, set(), line(90000, 0, 91000, 0))], [fed]) == [road]


# A routing tile with two edges, laid out like Valhalla's.
def varint(v):
    v = ~(v << 1) if v < 0 else v << 1
    out = b""
    while v >= 0x80:
        out += bytes([v & 0x7F | 0x80])
        v >>= 7
    return out + bytes([v])


def tile(version=b"3.9.2", use=0):
    text = b"\0KY 206\0Mill Road\0"
    shape = varint(38_000_000) + varint(-85_000_000) + varint(100) + varint(-250)
    way = 5_000_000_123
    info = struct.pack("<III", way & 0xFFFFFFFF, 88 << 16 | (way >> 32) << 24, 2 | len(shape) << 4)
    info += struct.pack("<II", 1 | 1 << 28, 8) + shape
    # Both directions share the road's details.
    edge = struct.pack("<6Q", 0, 0, use << 40 | 3 << 54, 1, 0, 0)
    head = bytearray(272)
    head[16:16 + len(version)] = version
    struct.pack_into("<Q", head, 40, 1 | 2 << 21)
    struct.pack_into("<I", head, 48, 1)
    struct.pack_into("<II", head, 104, 272 + 32 + 8 + 96, 272 + 32 + 8 + 96 + len(info))
    return bytes(head) + bytes(32 + 8) + edge * 2 + info + text


r, = b.tile_roads(tile())
assert (r.way, r.cls, r.mph, r.refs) == (5_000_000_123, 3, 88, {"KY 206"})
assert [(round(x, 6), round(y, 6)) for x, y in r.shape] == [(-85.0, 38.0), (-85.00025, 38.0001)]
assert list(b.tile_roads(tile(use=7))) == []  # an alley or driveway
try:
    list(b.tile_roads(tile(version=b"4.0.0")))
    raise AssertionError("read a tile of an unknown version")
except ValueError:
    pass

# The file.
with tempfile.TemporaryDirectory() as d:
    p = os.path.join(d, "x.bin")
    b.write({9: 55, 7: [(38.0, -85.0, 35), (38.1, -85.0, 0)], 12_345_678_901: [(1.0, 2.0, 45)]}, p)
    raw = open(p, "rb").read()
assert raw[:8] == b"SPDLIM1\n" and struct.unpack(">iii", raw[8:20]) == (3, 2, 3)
assert struct.unpack(">3q", raw[20:44]) == (7 << 24 | 0x800000, 9 << 24 | 55, 12_345_678_901 << 24 | 0x800001)
assert struct.unpack(">2i", raw[44:52]) == (0, 2)
assert struct.unpack(">9i", raw[52:]) == (3800000, -8500000, 35, 3810000, -8500000, 0, 100000, 200000, 45)
print("build_speed_limits: all checks passed")
