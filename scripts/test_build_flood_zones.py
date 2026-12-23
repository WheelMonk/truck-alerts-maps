#!/usr/bin/env python3
"""Checks for build_flood_zones.py: which FEMA zones count. Needs no network."""
import build_flood_zones as b


def z(zone, sub=None):
    return b.zone({"FLD_ZONE": zone, "ZONE_SUBTY": sub})


assert z("AE") == z("A", " ") == z("AO") == z("AH") == z("A99") == "a"
assert z("AE", "FLOODWAY") == z("AE", "ADMINISTRATIVE FLOODWAY") == z("VE", "RIVERINE FLOODWAY SHOWN IN COASTAL ZONE") == "w"
# In a culvert or pipe, so not over the ground.
assert z("AE", "FLOODWAY CONTAINED IN STRUCTURE") == "a"
assert z("VE") == z("V", "COASTAL FLOODPLAIN") == "c"
# Lower risk, unmapped, or water.
for other in ("X", "D", "OPEN WATER", "AREA NOT INCLUDED", "", None):
    assert z(other) is None, other
assert set(b.FIPS) == set(b.CODES.values()) and len(set(b.FIPS.values())) == 51
print("ok")
