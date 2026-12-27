#!/usr/bin/env python3
"""Quick checks of build_hotspots.py on made-up roads (no downloads). Needs numpy and shapely."""
import build_hotspots as b

RATE = b.FLAG_X  # any rate works; traffic below is set to give the expected crashes wanted
MI = 1 / 69.0  # degrees of latitude in a mile


def road(route, lat, lon, miles, expected, kind="US", number=17, cls=3, county=1, name="", parts=10):
    """A north-south road as [parts] sections that together expect [expected] crashes."""
    daily = expected / (miles * 365.25 * b.YEARS * RATE)
    step = miles / parts
    return [b.Section(route, i * step, step, cls, daily, kind, number, 1, county, name,
                      [[(lon, round(lat + i * step * MI, 5)), (lon, round(lat + (i + 1) * step * MI, 5))]]) for i in range(parts)]


def crash(lat, lon, numbers=(), cls=3, name="", ice=False, wet=False, dark=False):
    return b.Crash(lat, lon, wet, ice, dark, cls, set(numbers), name)


def spread(n, lat, lon, miles, **k):
    return [crash(lat + (i + 0.5) * miles * MI / n, lon, **k) for i in range(n)]


def names(crashes, sections):
    return [r["name"] for r in b.rate("SC", crashes, sections, RATE)[0]]


# Twice the average counts, less doesn't, and a crash or two on a quiet road doesn't.
r = road("A", 34, -80, 10, expected=5)
assert names(spread(14, 34, -80, 10, numbers=[17]), r) == ["US-17"]
assert names(spread(8, 34, -80, 10, numbers=[17]), r) == []
quiet = road("B", 34, -81, 10, expected=0.05)
assert names(spread(2, 34, -81, 10, numbers=[17]), quiet) == []

# Only the bad part of a long route is listed.
long = road("A", 34, -80, 30, expected=15, parts=30)
found, placed = b.rate("SC", spread(20, 34, -80, 10, numbers=[17]), long, RATE)
assert placed == 20 and len(found) == 1 and 9 < found[0]["miles"] < 11, found

# A crash on a side street isn't the highway's; one that names the highway is, even a bit off the line.
off = 0.0010  # ~92 m
assert b.assign([crash(34.05, -80.0002, cls=7)], r) == [None]
assert b.assign([crash(34.05, -80 - off, numbers=[17])], r)[0] is not None
assert b.assign([crash(34.05, -80 - off, numbers=[9])], r) == [None]
# At a crossing, the route on the record wins over a slightly closer road.
cross = road("C", 34, -80.0002, 10, expected=5, number=9)
got = b.assign([crash(34.05, -80.0002, numbers=[17])], r + cross)[0]
assert (r + cross)[got].number == 17

# Names: said aloud, so ids and junk are dropped.
assert b.tidy_name("PERRIN  DR", "x") == "Perrin Dr"
assert b.tidy_name("NW 27TH AVE", "x") == "NW 27th Ave"
assert b.tidy_name("01090001700N", "x") == "" and b.tidy_name("Unnamed road", "x") == ""

# What stands out.
assert b.condition(spread(6, 34, -80, 10, ice=True)) == "ice"
assert b.condition(spread(6, 34, -80, 10)) == ""

# Google's own polyline example.
assert b.encode([(38.5, -120.2), (40.7, -120.95), (43.252, -126.453)]) == "_p~iF~ps|U_ulLnnqC_mqNvxq`@"
assert len(b.join_lines([p for s in r for p in s.line])) == 1
print("build_hotspots: all checks passed")
