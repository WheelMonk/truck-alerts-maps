#!/usr/bin/env python3
"""Checks for build_hours.py: python3 scripts/test_build_hours.py"""
import argparse
import collections
import datetime as dt
import gzip
import json
import os
import random
import sqlite3
import sys
import tempfile
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_hours as b  # noqa: E402


def eq(got, want, what=""):
    if got != want:
        sys.exit(f"{what}: got {got!r}, want {want!r}")


def text(s, unstated=[]):  # noqa: B006
    w = b.parse(s, unstated)
    return w and b.week_text(w)


# --- reading hours
eq(text("24/7"), "|".join(["0-1440"] * 7))
eq(text("Mo-Su 00:00-24:00"), text("24/7"))
eq(text("Mo-Su 00:00-23:59"), text("24/7"), "23:59")
eq(text("08:00-20:00"), "|".join(["480-1200"] * 7))
eq(text("Mo-Fr 09:00-17:00; Sa 10:00-14:00"), "|".join(["540-1020"] * 5) + "|600-840|x")
eq(text("Mo-Fr 09:00-17:00, Sa 10:00-14:00", None), "|".join(["540-1020"] * 5) + "|600-840|?", "chains don't state Sunday")
eq(text("Mo, We 08:00-09:00"), "480-540|x|480-540|x|x|x|x", "comma in a day list")
eq(text("Mo-We,Sa-Su 04:30-19:00; Th closed", None), "270-1140|270-1140|270-1140|x|?|270-1140|270-1140")
eq(text("Mo-Fr 08:00-12:00,13:00-17:00; PH off"), "|".join(["480-720,780-1020"] * 5) + "|x|x")
eq(text("Mo-Su 10:00-20:00; Dec 25 off; We 12:00-20:00"), "600-1200|600-1200|720-1200|600-1200|600-1200|600-1200|600-1200", "later rule replaces")
eq(text("Mo-Fr 10:00-14:00, We 16:00-18:00"), "600-840|600-840|600-840,960-1080|600-840|600-840|x|x", "comma adds")
eq(text("Fr-Sa 17:00-02:00"), "x|x|x|x|1020-1560|1020-1560|x", "past midnight")
eq(text("Fr 17:00-24:00; Sa 00:00-02:00"), text("Fr 17:00-02:00"), "split at midnight")
eq(text("Fr 17:00-26:00"), text("Fr 17:00-02:00"))
eq(text("Mo-Fr 09:00-17:00;\n Sa\t10:00-14:00\n"), "|".join(["540-1020"] * 5) + "|600-840|x", "line breaks")
# Volunteers type anything: garbage must never stop the build.
rnd = random.Random(1)
bits = b.DAYS + ["PH", "SH", " ", "  ", ",", ";", "-", ":", "+", "\n", "\u2028", "08:00", "24:00", "26:00", "99:99", "off", "closed", "24/7", '"x"', "Dec 25", "week 1", "||", "(", "é"]
for _ in range(40000):
    b.parse("".join(rnd.choice(bits) for _ in range(rnd.randint(1, 12))), rnd.choice([[], None]))
for bad in ("sunrise-sunset", "Apr-Oct: Mo-Su 08:00-17:00", '"by appointment"', "Mo-Fr", "Mo[1] 09:00-10:00", "Mo-Fr 08:00+", "", None, "Mo 25:00-26:00"):
    eq(text(bad), None, f"{bad!r} isn't a plain weekly rule")

# --- newest wins; strictest when there's no telling
P = lambda s, u=None: b.parse(s, u)  # noqa: E731
A, C = P("Mo-Su 06:00-23:00"), P("Mo-Su 08:00-24:00")
eq(b.choose(A, "2026-12-20", "2026-12-20", C, "2026-12-12"), (A, b.SRC_OSM, "2026-12-20"), "checked later than the chain page")
eq(b.choose(A, "2025-01-01", "2026-12-20", C, "2026-12-12"), (C, b.SRC_CHAIN, "2026-12-12"), "checked earlier")
eq(b.choose(A, None, "2024-05-01", C, "2026-12-12"), (C, b.SRC_CHAIN, "2026-12-12"), "last edited before the chain page")
w, src, date = b.choose(A, None, "2026-12-20", C, "2026-12-12")
eq((b.week_text(w), src, date), ("|".join(["480-1380"] * 7), b.SRC_BOTH, None), "no telling: open only when both are")
eq(b.choose(A, None, None, None, None), (A, b.SRC_OSM, None), "one source, no date")
eq(b.choose(A, None, "2026-12-20", A, "2026-12-12")[1:], (b.SRC_CHAIN, "2026-12-12"), "both agree")
eq(b.strictest(P("Mo 08:00-12:00; Tu closed; We 08:00-09:00"), P("Mo 13:00-15:00; Tu 08:00-10:00; We 08:30-10:00")),
   [None, [], [[510, 540]], None, None, None, None], "no overlap = not stated, closed stays closed")
eq(b.strictest(P("Mo 08:00-12:00"), P("Mo 13:00-15:00")), None, "nothing left")

# --- holiday weeks are skipped (the 2026-12-19 run held Christmas hours)
ids = ["2026-12-19-13-33-01", "2026-12-12-13-32-53", "2026-12-05-13-32-33", "2026-11-28-13-32-35", "2026-11-21-13-32-33", "2026-08-01-00-00-00"]
eq(b.pick_runs(ids, dt.date(2026, 12, 22)), ["2026-12-12-13-32-53", "2026-12-05-13-32-33", "2026-11-28-13-32-35"])
eq(b.easter(2027), dt.date(2027, 3, 28))
eq(b.ordinary_week(dt.date(2026, 11, 21)), False, "Thanksgiving week")
eq(b.ordinary_week(dt.date(2027, 5, 29)), False, "Memorial Day week")

# --- a chain missing from the newest run keeps its older hours; a closed store doesn't come back
mk = lambda s, ids: [{"id": f"{s}{i}", "s": s} for i in ids]  # noqa: E731
new, old = mk("ok", range(9)) + mk("broke", range(1)), mk("ok", range(10)) + mk("broke", range(10))
cnt = lambda L: collections.Counter(p["s"] for p in L)  # noqa: E731
got = b.merge_runs([(new, cnt(new)), (old, cnt(old))])
eq((sum(p["s"] == "ok" for p in got), sum(p["s"] == "broke" for p in got)), (9, 10), "merge")

# --- reading a run's zip
feat = lambda i, lon, **t: json.dumps({"type": "Feature", "id": str(i), "properties": {"@spider": "x", **t}, "geometry": {"type": "Point", "coordinates": [lon, 37.0]}})  # noqa: E731
with tempfile.TemporaryDirectory() as d:
    z = os.path.join(d, "run.zip")
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("output/a.geojson", '{"type":"FeatureCollection","dataset_attributes":{},"features":[\n' + ",\n".join([
            feat(1, -77.0, shop="convenience", brand="Sheetz", opening_hours="24/7"),
            feat(2, 5.0, shop="convenience", brand="Spar", opening_hours="24/7"),
            feat(3, -77.0, shop="convenience", brand="Gone", opening_hours="24/7", end_date="yes"),
            feat(5, -77.1, amenity="fuel", brand="Cenex", **{"fuel:ethanol_free": "yes"}),
            feat(6, -77.2, amenity="fuel", brand="Cenex", opening_hours="24/7", **{"fuel:ethanol_free": "no"}),
        ]) + "\n]}\n")
        f.writestr("output/b.geojson", '{"type":"FeatureCollection","dataset_attributes":{"license":"Open Database License"},"features":[\n' + feat(4, -77.0, shop="books", name="B", opening_hours="24/7") + "\n]}\n")
    places, counts, free, _ = b.read_run(z, "2026-12-12")
    eq([p["id"] for p in places], ["1", "6"], "US, open, and free to reuse only")
    eq([(p["id"], p["e0"], p["name"]) for p in free], [("5", True, "Cenex"), ("6", False, "Cenex")], "ethanol-free, with or without hours")

    # --- a whole state
    def osm(i, lon, ts, **t):
        return json.dumps({"type": "Feature", "properties": {"@type": "node", "@id": i, "@timestamp": ts, **t}, "geometry": {"type": "Point", "coordinates": [lon, 37.0]}})
    T24, T26 = 1705374272, 1798000000  # January 2024, December 2026
    lines = [
        osm(1, -77.0, T24, amenity="fuel", name="Sheetz", **{"brand:wikidata": "Q1", "opening_hours": "Mo-Su 05:00-23:00"}),
        osm(2, -77.1, T26, amenity="fuel", brand="Shell", **{"brand:wikidata": "Q2"}),
        osm(3, -77.2, T26, amenity="cafe", name="Joe's", opening_hours="Mo-Fr 07:00-15:00"),
        osm(4, -77.3, T26, shop="convenience", name="7-Eleven", **{"brand:wikidata": "Q4"}),
        osm(5, -77.4, T26, amenity="parking", name="Lot"),
        osm(6, -77.5, T26, amenity="fast_food", name="Arby's", **{"brand:wikidata": "Q6", "opening_hours": "Mo-Su 10:00-23:00"}),
    ]
    lines += [
        osm(11, -78.0, T26, amenity="fuel", name="Cenex", **{"brand:wikidata": "Q11"}),
        osm(12, -78.1, T26, amenity="fuel", name="Cenex", **{"brand:wikidata": "Q11", "fuel:ethanol_free": "yes"}),
        osm(13, -78.2, T26, amenity="fuel", name="Bob's Gas", **{"fuel:e0": "yes"}),
        osm(14, -78.3, T26, amenity="fuel", name="Exxon", **{"fuel:e0": "unknown"}),
    ]
    free = {"amenity": "parking", "fee": "no", "access": "yes"}
    lines += [osm(20 + i, -79.0 - i / 100, T26, **{**free, **t}) for i, t in enumerate([
        {"name": "Town Lot", "capacity": "40", "maxstay": "2 hours", "opening_hours": "Mo-Su 06:00-22:00"},
        {"parking": "street_side", "access": "permissive", "opening_hours": "sunrise-sunset", "maxstay": "unlimited"},
        {"opening_hours": "Jun-Aug 08:00-20:00", "maxstay:conditional": "2 hours @ (08:00-18:00)"},
        {"access": "customers"}, {"access": ""}, {"fee": ""}, {"fee": "yes"}, {"fee:conditional": "yes @ (Mo-Fr 08:00-17:00)"},
        {"motorcar": "no"}, {"capacity": "6", "capacity:disabled": "6"}, {"description": "Visitors only, metered (8a.m.-5p.m., M-F)"},
    ])]
    lines.append(lines[-11])  # the same one twice
    # Joe's mapped again on the same spot, without hours, twice.
    lines += [osm(i, -77.2, T26, amenity="cafe", name="Joe's") for i in (7, 8)]
    src = os.path.join(d, "o.seq"); open(src, "w").write("\n".join("\x1e" + x for x in lines))
    poly = os.path.join(d, "p.poly"); open(poly, "w").write("va\n1\n -84 36\n -75 36\n -75 40\n -84 40\nEND\nEND\n")
    c = lambda i, lon, k, w, h: {"id": i, "s": "s", "k": k, "p": [37.0002, lon], "n": [], "w": w, "h": h, "d": "2026-12-12"}  # noqa: E731
    ch = os.path.join(d, "c.gz")
    with gzip.open(ch, "wt") as f:
        for x in [c("a", -77.0, ["amenity", "fuel"], "Q1", "24/7"), c("b", -77.1, ["shop", "convenience"], "Q2", "Mo-Su 06:00-22:00"),
                  c("d", -77.3, ["amenity", "fuel"], "Q4", "24/7"), c("e", -77.5, ["amenity", "fast_food"], "Q6", "Mo-Su 11:00-22:00")]:
            f.write(json.dumps(x) + "\n")
        for i, lon, e0 in [("f1", -78.001, True), ("f2", -78.1, False), ("f3", -78.5, True), ("f4", -78.6, False), ("f5", -74.995, True)]:
            f.write(json.dumps({"id": i, "s": "cenex", "p": [37.0002, lon], "n": ["cenex"], "w": "Q11", "d": "2026-12-12", "e0": e0,
                                "name": "Cenex", "addr": "1 Main St"}) + "\n")
    out = os.path.join(d, "h.sqlite")
    b.state(argparse.Namespace(osm=src, poly=poly, chains=ch, out=out), zone_at=lambda *_: "America/New_York")
    db = sqlite3.connect(out)
    eq(db.execute("SELECT count(*) FROM place").fetchone()[0], 10, "parking lots only with hours, no doubles")
    rows = {n: (k, h, s, dd) for n, k, h, s, dd in db.execute("SELECT p.name, p.kind, w.hours, p.src, p.date FROM place p LEFT JOIN week w ON w.id = p.week")}
    e0 = db.execute("SELECT lat, lon, name, addr, src, date FROM ethanol_free ORDER BY lon DESC").fetchall()
    parking = db.execute("SELECT * FROM free_parking ORDER BY lon DESC").fetchall()
    db.close()
    eq(e0, [(37.0, -78.0, "Cenex", "", 1, "2026-12-12"), (37.0, -78.2, "Bob's Gas", "", 0, None),
            (37.0002, -78.5, "Cenex", "1 Main St", 1, "2026-12-12")], "ethanol-free: on the map's station, chain's no wins, not mapped, not out of state")
    eq(parking, [(37.0, -79.0, "Town Lot", "", "Parking lot", 40, 120, "|".join(["360-1320"] * 7)),
                 (37.0, -79.01, "", "", "Street parking", None, 0, "daylight"),
                 (37.0, -79.02, "", "", "Parking lot", None, -1, "limited")], "only parking that is surely free and public, once each")
    eq(rows["Sheetz"], ("Gas station", text("24/7"), 1, "2026-12-12"), "newer chain hours")
    eq(rows["Shell"], ("Gas station", "|".join(["360-1320"] * 7), 1, "2026-12-12"), "store hours stand in for the pumps")
    eq(rows["Joe's"], ("Cafe", "|".join(["420-900"] * 5) + "|x|x", 0, None), "OpenStreetMap only")
    eq(rows["7-Eleven"], ("Convenience store", None, 0, None), "pump hours never stand in for the store")
    eq(rows["Arby's"], ("Fast food", "|".join(["660-1320"] * 7), 2, None), "strictest of both")
print("build_hours: all checks passed")
