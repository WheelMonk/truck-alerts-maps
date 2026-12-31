#!/usr/bin/env python3
"""Checks for build_road_temps.py on made-up stations: python3 scripts/test_build_road_temps.py"""
import build_road_temps as b

NOW = 1798646400  # 2026-12-30 16:00 UTC


def row(at="2026-12-30T15:40:00Z", lat=40.03387, lon=-76.53385, tmpf=30.0, **more):
    return {"utc_valid": at, "lat": lat, "lon": lon, "tmpf": tmpf, **more}


assert b.read(row(tsf0=31.04, scond0="Wet"), NOW) == [40.034, -76.534, NOW - 1200, 31.0, 0]
# The coldest lane counts, and ice on any of them.
assert b.read(row(tsf0=33.0, scond0="Ice", tsf1=29.0, scond1="Dry"), NOW)[3:] == [29.0, 1]
# "Ice" on a warm road is a broken sensor, and a watch isn't ice.
assert b.read(row(tsf0=60.0, scond0="Ice"), NOW)[4] == 0
assert b.read(row(tsf0=30.0, scond0="Snow/Ice Watch"), NOW)[4] == 0
# Far from the air's temperature, impossible, or one far below its neighbors.
assert b.read(row(tmpf=60.0, tsf0=-29.9), NOW) is None
assert b.read(row(tmpf=None, tsf0=173.8), NOW) is None
assert b.read(row(tsf0=10.0, tsf1=31.0, tsf2=32.0), NOW)[3] == 31.0
# No sensor, too old, from the future, no position.
assert b.read(row(), NOW) is None
assert b.read(row(at="2026-12-30T11:00:00Z", tsf0=30.0), NOW) is None
assert b.read(row(at="2026-12-30T18:00:00Z", tsf0=30.0), NOW) is None
assert b.read(row(lat=None, tsf0=30.0), NOW) is None
# The same place twice: the newest.
d = b.build([row(tsf0=30.0), row(at="2026-12-30T15:50:00Z", tsf0=28.0), row(at="2026-12-30T15:30:00Z", tsf0=35.0), row(lat=41.0)], NOW)
assert [s[3] for s in d["stations"]] == [28.0], d
print("ok")
