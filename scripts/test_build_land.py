#!/usr/bin/env python3
"""Checks for build_land.py: what each PAD-US record turns into, and repeats being dropped. Needs shapely."""
import build_land as b


def rec(cat="Fee", own=("FED", "USFS"), mang=("FED", "USFS"), d="NF", name="George Washington National Forest", a="OA", lo="", lm=""):
    return {"Category": cat, "Own_Type": own[0], "Own_Name": own[1], "Mang_Type": mang[0], "Mang_Name": mang[1], "Des_Tp": d,
            "Unit_Nm": name, "Pub_Access": a, "Loc_Own": lo, "Loc_Mang": lm}


def square(x, y, w, h=None):
    h = h or w
    return {"type": "Polygon", "coordinates": [[[x, y], [x + w, y], [x + w, y + h], [x, y + h], [x, y]]]}


UNK = ("UNK", "UNK")
P = b.props

p = P(rec())
assert (p["c"], p["g"], p["m"], p["n"]) == ("own", "usfs", "USFS", "George Washington National Forest") and "o" not in p, p
# Outer boundaries, offshore blocks and land only proposed aren't anyone's land.
assert P(rec(cat="Proclamation", own=("DESG", "DESG"), d="PROC")) is None
assert P(rec(cat="Marine", own=("FED", "BOEM"), mang=("FED", "BOEM"), d="OCS")) is None
assert P(rec(own=("LOC", "CNTY"), mang=("LOC", "CNTY"), d="LCA", name="Proposed Open Space")) is None
# A wilderness lies over the forest; a military base or reservation is land of its own.
assert P(rec(cat="Designation", own=("DESG", "DESG"), d="WA", name="Thunder Ridge Wilderness"))["c"] == "in"
q = P(rec(cat="Proclamation", own=("DESG", "DESG"), mang=("FED", "DOD"), d="MIL", name="Fort Belvoir", a="XA"))
assert (q["c"], q["g"], q["m"]) == ("own", "mil", "DOD") and "o" not in q, q
q = P(rec(cat="Proclamation", own=("DESG", "DESG"), mang=("TRIB", "TRIB"), d="TRIBL", name="Zuni Reservation", a="UK"))
assert (q["c"], q["g"], q["n"]) == ("own", "trib", "Zuni Reservation"), q
# Census statistical areas aren't tribal land.
trib = dict(cat="Proclamation", own=("DESG", "DESG"), mang=("TRIB", "TRIB"), d="TRIBL")
assert P(rec(**trib, name="Chickaloon Alaska Native Village Statistical Area")) is None
assert P(rec(**trib, name="Cherokee OTSA")) is None and P(rec(**trib, name="Cherokee", lm="G2140")) is None
assert P(rec(**trib, name="Osage Reservation", lm="G2101"))["g"] == "trib"
q = P(rec(cat="Designation", own=("STAT", "SFW"), mang=("STAT", "SFW"), d="SREC", name="Rural Retreat Lake"))
assert (q["c"], q["g"]) == ("own", "state"), q
# Easements never carry a name: many are the landowner's.
q = P(rec(cat="Easement", own=("PVT", "PVT"), mang=("STAT", "OTHS"), d="AGRE", name="Doe, Jane K. and John", a="XA"))
assert q == {"c": "ease", "g": "state", "m": "OTHS", "d": "AGRE", "a": "XA"}, q
# An unknown manager falls back on the owner, then on the kind of owner or land.
assert P(rec(own=("STAT", "SDC"), mang=UNK, d="SP"))["m"] == "SDC"
assert P(rec(own=("LOC", "UNK"), mang=UNK, d="LP"))["g"] == "local"
assert P(rec(own=UNK, mang=UNK, d="SCA"))["g"] == "state"
assert P(rec(own=UNK, mang=UNK, d="SDA"))["g"] == "other"
# A different owner is kept.
q = P(rec(own=("FED", "BLM"), mang=("LOC", "CNTY"), d="LREC", name="SARA PARK", lm="Mohave County"))
assert (q["g"], q["o"], q["l"], q["n"]) == ("local", "BLM", "Mohave County", "Sara Park"), q
assert "l" not in P(rec(own=("LOC", "CITY"), mang=("LOC", "CITY"), d="LP", lm="City Land"))
assert "l" not in P(rec(own=("LOC", "CITY"), mang=("LOC", "CITY"), d="LP", lm="Unknown"))
# Names are put the way they're said; codes and parcel numbers aren't names.
for raw, want in [("Peoria, City of", "City of Peoria"), ("FLAGSTAFF CITY OF", "City of Flagstaff"), ("Los Angeles, County of", "Los Angeles County"),
                  ("San Francisco, City and County of", "City and County of San Francisco"), ("PIMA COUNTY", "Pima County"),
                  ("Marin County Parks Department, County of", "Marin County Parks Department"), ("City of Mesa", "City of Mesa"), ("COT PARKS AND RECREATION", "City of Tucson Parks and Recreation"), ("G2101", None)]:
    assert P(rec(own=("LOC", "CITY"), mang=("LOC", "CITY"), d="LP", lm=raw)).get("l") == want, raw
for raw, want in [("217-09-017B", None), ("217-09-012a,b&c, 217-09-015", None), ("Loth429", None), ("Bigger'S Park", "Bigger's Park"), ("7 Mile Ballpark", "7 Mile Ballpark"), ("Section 36", "Section 36"),
                  ("SOLDIER'S CREEK PARK", "Soldier's Creek Park"), ("Mt. Rogers", "Mt. Rogers")]:
    assert P(rec(name=raw)).get("n") == want, raw

feat = lambda r, g: {"type": "Feature", "properties": r, "geometry": g}  # noqa: E731
sp = dict(own=("STAT", "SDC"), d="SP")
items, stats = b.clean([
    feat(rec(own=("STAT", "UNK"), mang=UNK, d="SP", name="York River State Park"), square(0, 0, 1)),
    feat(rec(**sp, mang=("STAT", "SDC"), name="York River State Park"), square(0.02, 0, 1)),  # the same park again
    feat(rec(), square(5, 0, 4)),
    feat(rec(cat="Designation", own=("DESG", "DESG"), d="WA", name="Ramseys Draft Wilderness"), square(5, 0, 4)),  # not a repeat
    feat(rec(own=("STAT", "SFW"), mang=("STAT", "SFW"), d="SCA", name="Inside the forest"), square(6, 1, 1)),  # a real overlap
    feat(rec(own=("LOC", "CITY"), mang=("LOC", "CITY"), d="LP", name="Next door"), square(9, 0, 1)),  # only touches
    feat(rec(name="Broken"), {"type": "Polygon", "coordinates": [[[20, 0], [21, 1], [21, 0], [20, 1], [20, 0]]]}),  # a bow tie
])
names = [p["n"] for p, _ in items]
assert names.count("York River State Park") == 1 and len(items) == 6, names
assert next(p for p, _ in items if p["n"].startswith("York"))["m"] == "SDC"
assert stats["repeats dropped"] == 1 and all(g.is_valid and g.area > 0 for _, g in items)
print("build_land: all checks passed")
