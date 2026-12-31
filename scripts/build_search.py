#!/usr/bin/env python3
"""Builds search.sqlite, the offline destination search index in each state map pack.

Input: OpenStreetMap features as GeoJSON text sequences, from
    osmium export search.osm.pbf -f geojsonseq -a type,id
Output: a SQLite file the app searches with plain FTS4 (built into every Android version):
    place(id INTEGER PRIMARY KEY, name, kind, detail, lat REAL, lon REAL, weight REAL)
    place_fts: contentless FTS4 (docid = place.id) over one column, search

What goes in:
    towns and other named places, named points of interest (gas stations, rest areas, shops,
    parks, hospitals ...), street addresses, and named streets (once per name per ~5 km).
Each row's search text holds its name, other names, kind, address and nearest town, normalized
the same way as PlaceSearch.normalize in the app (lowercase ASCII words).

Usage: build_search.py features.geojsonseq search.sqlite
"""
import json
import math
import os
import re
import sqlite3
import sys
import unicodedata

PLACE_KINDS = {  # place=* -> (label, weight)
    "city": ("City", 400), "town": ("Town", 150), "village": ("Village", 40), "hamlet": ("Hamlet", 8),
    "suburb": ("Neighborhood", 20), "quarter": ("Neighborhood", 10), "neighbourhood": ("Neighborhood", 5),
    "locality": ("Locality", 3), "island": ("Island", 5), "county": ("County", 60),
}
# Labels for common points of interest; anything else gets its tag value tidied up.
POI_LABELS = {
    ("amenity", "fuel"): ("Gas station", 3), ("amenity", "charging_station"): ("EV charging", 1.5),
    ("highway", "rest_area"): ("Rest area", 4), ("highway", "services"): ("Travel plaza", 4),
    ("amenity", "hospital"): ("Hospital", 6), ("amenity", "clinic"): ("Clinic", 2),
    ("amenity", "police"): ("Police", 2), ("amenity", "fire_station"): ("Fire station", 1.5),
    ("amenity", "pharmacy"): ("Pharmacy", 2), ("amenity", "restaurant"): ("Restaurant", 1.5),
    ("amenity", "fast_food"): ("Fast food", 1.5), ("amenity", "cafe"): ("Cafe", 1.2),
    ("amenity", "parking"): ("Parking", 0.6), ("amenity", "place_of_worship"): ("Place of worship", 1),
    ("amenity", "school"): ("School", 1.2), ("amenity", "college"): ("College", 3), ("amenity", "university"): ("University", 8),
    ("amenity", "post_office"): ("Post office", 1.5), ("amenity", "bank"): ("Bank", 1), ("amenity", "toilets"): ("Restrooms", 0.8),
    ("shop", "car_repair"): ("Auto repair", 2), ("shop", "car_parts"): ("Auto parts", 2), ("shop", "tyres"): ("Tire shop", 2),
    ("shop", "supermarket"): ("Grocery store", 2), ("shop", "convenience"): ("Convenience store", 1.5),
    ("shop", "hardware"): ("Hardware store", 1.5), ("shop", "doityourself"): ("Hardware store", 2),
    ("tourism", "hotel"): ("Hotel", 2), ("tourism", "motel"): ("Motel", 2), ("tourism", "camp_site"): ("Campground", 2),
    ("tourism", "caravan_site"): ("RV park", 2), ("tourism", "attraction"): ("Attraction", 2), ("tourism", "museum"): ("Museum", 2),
    ("tourism", "viewpoint"): ("Viewpoint", 1.5), ("leisure", "park"): ("Park", 2), ("leisure", "nature_reserve"): ("Nature reserve", 3),
    ("boundary", "national_park"): ("National park", 20), ("boundary", "protected_area"): ("Protected area", 3),
    ("aeroway", "aerodrome"): ("Airport", 20), ("railway", "station"): ("Train station", 3),
}
POI_KEYS = ("amenity", "shop", "tourism", "leisure", "aeroway", "highway", "boundary", "railway", "office", "craft", "healthcare", "historic", "natural")
STREET_CLASSES = {
    "motorway", "trunk", "primary", "secondary", "tertiary", "unclassified", "residential", "living_street",
    "service", "track", "road", "motorway_link", "trunk_link", "primary_link", "secondary_link", "tertiary_link",
}
OTHER_NAMES = ("alt_name", "official_name", "short_name", "old_name", "brand", "operator", "ref")
# Abbreviations that aren't a prefix of the full word: the full word is added to the search text so
# "Old Mill Rd" is found by "old mill road" (the app turns a typed "rd" into "road*").
# Keep in step with PlaceSearch.EXPAND in the app.
EXPAND = {
    "rd": "road", "dr": "drive", "ln": "lane", "ct": "court", "blvd": "boulevard",
    "hwy": "highway", "pkwy": "parkway", "trl": "trail", "tpke": "turnpike", "mt": "mount",
    "ft": "fort", "ne": "northeast", "nw": "northwest", "se": "southeast", "sw": "southwest",
    "sq": "square", "ctr": "center", "jct": "junction", "fwy": "freeway", "expy": "expressway",
}
STREET_CELL = 0.05  # degrees (~5 km): one street entry per name per cell
TOWN_CELL = 0.1


def normalize(text):
    """Same as PlaceSearch.normalize in the app: lowercase ASCII words."""
    t = unicodedata.normalize("NFKD", text)
    t = "".join(c for c in t if not unicodedata.combining(c)).lower().replace("'", "")
    return re.sub(r"[^a-z0-9]+", " ", t).strip()


def search_text(words):
    t = normalize(" ".join(w for w in words if w))
    extra = [EXPAND[w] for w in t.split() if w in EXPAND]
    return " ".join([t] + extra)


def tidy(value):
    return value.replace("_", " ").replace(";", ", ").capitalize()


def point_of(geom):
    """A representative point: the point itself, the middle vertex of a line, the box centre of an area."""
    t, c = geom.get("type"), geom.get("coordinates")
    if not c:
        return None
    if t == "Point":
        return c[1], c[0]
    if t == "LineString":
        p = c[len(c) // 2]
        return p[1], p[0]
    ring = c[0] if t == "Polygon" else c[0][0] if t == "MultiPolygon" else None
    if not ring:
        return None
    lons = [p[0] for p in ring]
    lats = [p[1] for p in ring]
    return (min(lats) + max(lats)) / 2, (min(lons) + max(lons)) / 2


def read_features(path):
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip().lstrip("\x1e")
            if not line:
                continue
            try:
                feat = json.loads(line)
            except ValueError:
                continue
            p = point_of(feat.get("geometry") or {})
            if p:
                yield feat.get("properties") or {}, feat.get("geometry", {}).get("type"), p


class Towns:
    """Nearest city, town or village, to say where a street or shop is."""

    def __init__(self):
        self.cells = {}

    def add(self, name, lat, lon, weight):
        key = (math.floor(lat / TOWN_CELL), math.floor(lon / TOWN_CELL))
        self.cells.setdefault(key, []).append((name, lat, lon, weight))

    def near(self, lat, lon):
        cy, cx = math.floor(lat / TOWN_CELL), math.floor(lon / TOWN_CELL)
        k = math.cos(math.radians(lat)) ** 2
        best, best_score = None, 0.0
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                for name, la, lo, w in self.cells.get((cy + dy, cx + dx), ()):
                    d2 = (la - lat) ** 2 + (lo - lon) ** 2 * k
                    if d2 > (TOWN_CELL * 1.2) ** 2:
                        continue
                    s = math.sqrt(w) / (d2 + 0.0002)  # bigger towns reach further
                    if s > best_score:
                        best, best_score = name, s
        return best


def address_of(tags):
    num, street = tags.get("addr:housenumber"), tags.get("addr:street")
    if num and street:
        return f"{num} {street}"
    return street or tags.get("addr:place") or ""


def build(src, dst):
    towns = Towns()
    for tags, _, (lat, lon) in read_features(src):
        kind = PLACE_KINDS.get(tags.get("place"))
        if kind and tags.get("name") and tags.get("place") in ("city", "town", "village", "hamlet"):
            towns.add(tags["name"], lat, lon, kind[1])

    if os.path.exists(dst):
        os.remove(dst)
    db = sqlite3.connect(dst)
    db.executescript("""
        PRAGMA journal_mode = OFF; PRAGMA synchronous = OFF; PRAGMA page_size = 4096;
        CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE place(id INTEGER PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL,
                           lat REAL NOT NULL, lon REAL NOT NULL, weight REAL NOT NULL);
        CREATE VIRTUAL TABLE place_fts USING fts4(content="", search);
    """)
    seen_streets = set()
    rows, n = [], 0
    counts = {}

    def add(name, kind, detail, lat, lon, weight, words):
        nonlocal n
        n += 1
        counts[kind] = counts.get(kind, 0) + 1
        rows.append((n, name, kind, detail, round(lat, 6), round(lon, 6), weight, search_text(words)))
        if len(rows) >= 50000:
            flush()

    def flush():
        db.executemany("INSERT INTO place VALUES (?,?,?,?,?,?,?)", [r[:7] for r in rows])
        db.executemany("INSERT INTO place_fts(docid, search) VALUES (?,?)", [(r[0], r[7]) for r in rows])
        rows.clear()

    db.execute("BEGIN")
    for tags, gtype, (lat, lon) in read_features(src):
        name = tags.get("name")
        others = [tags.get(k) for k in OTHER_NAMES]
        place = PLACE_KINDS.get(tags.get("place"))
        if place and name:
            town = towns.near(lat, lon) if tags.get("place") not in ("city", "town") else None
            detail = f"near {town}" if town and town != name else ""
            add(name, place[0], detail, lat, lon, place[1], [name, *others, place[0], town])
            continue

        hw = tags.get("highway")
        if name and hw in STREET_CLASSES and gtype in ("LineString", "MultiLineString"):
            key = (normalize(name), math.floor(lat / STREET_CELL), math.floor(lon / STREET_CELL))
            if key in seen_streets:
                continue
            seen_streets.add(key)
            town = towns.near(lat, lon)
            add(name, "Street", town or "", lat, lon, 1.0, [name, tags.get("ref"), "street", town])
            continue

        label = None
        for k in POI_KEYS:
            v = tags.get(k)
            if v and v not in ("yes", "no"):
                label = POI_LABELS.get((k, v)) or (None if k == "highway" else (tidy(v), 1.0))
                if label:
                    break
        # The app's "find a hospital" looks for the kind "Hospital" only.
        if label and label[0] == "Hospital" and tags.get("emergency") == "no":
            label = ("Hospital without emergency room", 4)
        town = None
        # Many rest areas have no name in OSM; the app's rest area prompts still need them.
        unnamed_stop = bool(label) and label[0] in ("Rest area", "Travel plaza") and not (name or tags.get("brand"))
        if label and (name or tags.get("brand") or unnamed_stop):
            town = tags.get("addr:city") or towns.near(lat, lon)
            addr = address_of(tags)
            detail = ", ".join(x for x in (addr, f"near {town}" if unnamed_stop and town else town) if x)
            title = name or tags.get("brand") or label[0]
            add(title, label[0], detail, lat, lon, label[1], [title, *others, label[0], addr, town, tags.get("addr:postcode")])
            continue

        if tags.get("addr:housenumber") and tags.get("addr:street"):
            town = tags.get("addr:city") or towns.near(lat, lon)
            detail = ", ".join(x for x in (town, tags.get("addr:postcode")) if x)
            add(address_of(tags), "Address", detail, lat, lon, 1.0, [address_of(tags), town, tags.get("addr:postcode")])

    flush()
    db.execute("INSERT INTO meta VALUES ('format', '1')")
    db.execute("INSERT INTO meta VALUES ('rows', ?)", (str(n),))
    db.execute("COMMIT")
    db.execute("INSERT INTO place_fts(place_fts) VALUES ('optimize')")
    db.commit()
    db.execute("VACUUM")
    db.close()
    print(f"{n:,} places: " + ", ".join(f"{k} {v:,}" for k, v in sorted(counts.items(), key=lambda x: -x[1])[:15]))


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    build(sys.argv[1], sys.argv[2])
