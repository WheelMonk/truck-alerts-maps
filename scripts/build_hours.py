#!/usr/bin/env python3
"""Builds business_hours.sqlite, the opening hours of named places in each state map pack.

Two sources:
  - OpenStreetMap's opening_hours tag. It rarely says when the hours were checked.
  - All The Places (https://www.alltheplaces.xyz, CC0): hours read from the chains' own store pages about
    every week, so each run's hours have a date.

Which hours a place gets (Taylor's rule: the newest hours; with no date to go by, the strictest):
  1. OpenStreetMap says when its hours were checked: the newer of that and the chain's date wins.
  2. It doesn't, but the place was last edited before the chain's page was read: the hours can't be newer
     than that edit, so the chain's hours win.
  3. It doesn't, and the place was edited later: nobody can say which is newer, so the place counts as open
     only when both say so.
A place in only one source gets that source's hours, with the date when there is one.

Chain pages show the hours of the week they're read in, so a run whose week has a public holiday would turn
Christmas hours into every week's hours: those runs are skipped. Chains also drop out of single runs when a
website changes; then the last good run's hours are used, with that run's date.

The file also lists the gas stations that sell ethanol-free gasoline (table ethanol_free), from OpenStreetMap's
fuel:ethanol_free / fuel:e0 tags and the same chain pages (Sheetz, Buc-ee's, Gate, Cenex ... say so themselves).
A chain page that says no wins over an older map tag. Pure-Gas.org, the biggest list, is CC BY-NC (no commercial
use), so it is not used.

And the parking that is both free and open to the public (table free_parking), from OpenStreetMap's fee and access tags.
Only places tagged with both count, and none that charge at some hours, take permits or are for a few kinds of drivers
only. Most parking (about three in four) isn't tagged with either, so a spot that isn't listed may still be free.

Usage:
  build_hours.py chains --out chains.jsonl.gz [--today 2026-12-22]
  build_hours.py state --osm places.geojsonseq --poly state.poly --chains chains.jsonl.gz --out business_hours.sqlite

places.geojsonseq comes from: osmium export poi.osm.pbf -f geojsonseq -a type,id,timestamp
The app reads the file with core/hours/BusinessHours.kt.
"""
import argparse
import collections
import concurrent.futures
import datetime as dt
import gzip
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from build_search import POI_LABELS, address_of, normalize, point_of, read_features, tidy  # noqa: E402

HISTORY = "https://data.alltheplaces.xyz/runs/history.json"
RUNS = 3            # ordinary-week runs to read
FUEL_RUNS = 2       # newest runs to read for ethanol-free gas
BROKEN = 0.7        # a chain with under this share of an older run's places is taken as broken in the newer run
DAY = 1440
DAYS = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]
MONTH = "Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec"

# ---------------------------------------------------------------- opening hours text

_DAY = "(?:Mo|Tu|We|Th|Fr|Sa|Su|PH|SH)"
_SEL = rf"{_DAY}(?:\s*-\s*{_DAY})?(?:\s*,\s*{_DAY}(?:\s*-\s*{_DAY})?)*"
_RULE = re.compile(rf"^(?:({_SEL})\s*:?\s+)?(\S.*)$")
_SPAN = re.compile(r"^(\d\d?):(\d\d)\s*-\s*(\d\d?):(\d\d)$")
# "Dec 25 off": the app warns about public holidays by itself.
_DATE_OFF = re.compile(rf"^(?:(?:{MONTH}) \d\d?(?:\s*-\s*(?:(?:{MONTH}) )?\d\d?)?(?:\s*,\s*)?)+ (?:off|closed)$")


def parse(text, unstated):
    """opening_hours text as 7 days (Monday first), each a list of [open, close] minutes from that day's midnight
    (close goes past 1440 for hours after midnight). A day no rule names gets [unstated]: [] for OpenStreetMap, where
    that means closed, None for chain pages, where it may also mean unreadable. None when it isn't a plain weekly rule."""
    text = " ".join((text or "").split())  # some entries hold line breaks
    if not text:
        return None
    if text == "24/7":
        return [[[0, DAY]] for _ in DAYS]
    # ";" starts a rule that replaces earlier hours for its days; ", Sa ..." adds to them.
    rules = []
    for part in text.split(";"):
        pieces = re.split(rf",\s*(?={_SEL}\s*:?\s+(?:\d|off|closed))", part.strip())
        # A comma inside a day list ("Mo, We 08:00") isn't a new rule.
        merged = []
        for p in pieces:
            if merged and re.fullmatch(_SEL, merged[-1].strip()):
                merged[-1] += "," + p
            else:
                merged.append(p)
        rules += [(p.strip(), i > 0) for i, p in enumerate(merged) if p.strip()]
    week = [None] * 7
    for rule, adds in rules:
        if _DATE_OFF.match(rule):
            continue
        m = _RULE.match(rule)
        if not m:
            return None
        sel, hours = m.group(1), m.group(2).strip()
        days = set(range(7))
        if sel:
            days = set()
            for part in re.split(r"\s*,\s*", sel.strip()):
                a, _, b = (x.strip() for x in part.partition("-"))
                if a in ("PH", "SH") or b in ("PH", "SH"):
                    continue
                i, j = DAYS.index(a), DAYS.index(b or a)
                days.update((i + k) % 7 for k in range((j - i) % 7 + 1))
            if not days:
                continue  # only about holidays
        if hours.lower() in ("off", "closed"):
            for d in days:
                week[d] = []
            continue
        spans = []
        for t in re.split(r"\s*,\s*", hours):
            m = _SPAN.match(t)
            if not m:
                return None
            h1, m1, h2, m2 = map(int, m.groups())
            a, b = h1 * 60 + m1, h2 * 60 + m2
            if a >= DAY or b > 2 * DAY or m1 > 59 or m2 > 59:
                return None
            if b in (DAY - 1, 2 * DAY - 1):
                b += 1  # 23:59 means midnight
            if b <= a:
                b += DAY
            if b - a > DAY:
                return None
            spans.append([a, b])
        for d in days:
            week[d] = (week[d] or []) + spans if adds else list(spans)
    if all(d is None for d in week):
        return None
    return tidy_week([unstated if d is None else d for d in week])


def union(spans):
    out = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def tidy_week(week):
    """Joins overlapping spans, and moves an after-midnight piece (Sa 00:00-02:00) to the evening it belongs to (Fr ...-26:00)."""
    week = [None if d is None else union(d) for d in week]
    for i in range(7):
        today, before = week[i], week[i - 1]
        if today and before and today[0][0] == 0 and today[0][1] <= 360 and before[-1][1] == DAY and before[-1][0] > 0:
            before[-1][1] = DAY + today[0][1]
            week[i] = today[1:]
    return week


def strictest(a, b):
    """Open only when both are. A day either source doesn't state, or where they never overlap, isn't stated (None)."""
    out = []
    for x, y in zip(a, b):
        if x == [] or y == []:
            out.append([])
        elif x is None or y is None:
            out.append(None)
        else:
            both = [[max(p[0], q[0]), min(p[1], q[1])] for p in x for q in y if max(p[0], q[0]) < min(p[1], q[1])]
            out.append(union(both) or None)
    return None if all(d is None for d in out) else out


def week_text(week):
    """The form the app reads: days Monday first, split by "|"; "?" not stated, "x" closed, else "480-1260,..."."""
    return "|".join("?" if d is None else ",".join(f"{a}-{b}" for a, b in d) or "x" for d in week)


# ---------------------------------------------------------------- what kind of place

# Places people plan to arrive at while they're open, listed even without hours so the app can say "not listed".
EXPECT = {"amenity": {
    "fuel", "charging_station", "restaurant", "fast_food", "cafe", "bar", "pub", "ice_cream", "food_court", "biergarten",
    "pharmacy", "bank", "post_office", "library", "clinic", "doctors", "dentist", "veterinary", "car_wash", "car_rental",
    "vehicle_inspection", "cinema", "marketplace", "townhall", "money_transfer", "bureau_de_change", "recycling",
}, "shop": None, "craft": None, "tourism": {"museum", "gallery", "zoo", "aquarium", "theme_park"}, "leisure": {"fitness_centre", "bowling_alley"}}
KEYS = ("amenity", "shop", "tourism", "leisure", "office", "healthcare", "craft")
# Departments inside a bigger store keep their own hours.
DEPARTMENTS = {"optician", "hearing_aids", "car_repair", "tyres", "photo", "chemist", "money_lender", "travel_agency", "florist", "bakery", "deli", "alcohol", "hairdresser", "garden_centre"}
FOOD = {"restaurant", "fast_food", "cafe", "ice_cream"}


def kind_of(tags):
    for k in KEYS:
        v = tags.get(k)
        if v and v not in ("yes", "no", "vacant"):
            return k, v
    return None


def expected(kind):
    allowed = EXPECT.get(kind[0], ())
    return allowed is None or kind[1] in allowed


def fits(osm, chain):
    """0 = the same kind of place, 1 = close enough when the brand matches, None = different.
    A store's hours may stand in for its pumps, never the other way: pumps often run all night at a closed store."""
    if osm == chain:
        return 0
    if osm[1] in FOOD and chain[1] in FOOD:
        return 1
    if osm == ("amenity", "fuel") and chain == ("shop", "convenience"):
        return 1
    if osm[0] == chain[0] == "shop" and osm[1] not in DEPARTMENTS and chain[1] not in DEPARTMENTS:
        return 1
    return None


# ---------------------------------------------------------------- All The Places

def nth(year, month, weekday, n):
    d = dt.date(year, month, 1)
    d += dt.timedelta((weekday - d.weekday()) % 7 + 7 * (n - 1))
    return d


def easter(y):
    a, b, c = y % 19, y // 100, y % 100
    d = (19 * a + b - b // 4 - (b - (b + 8) // 25 + 1) // 3 + 15) % 30
    e = (32 + 2 * (b % 4) + 2 * (c // 4) - d - c % 4) % 7
    f = d + e - 7 * ((a + 11 * d + 22 * e) // 451) + 114
    return dt.date(y, f // 31, f % 31 + 1)


def holidays(y):
    memorial = nth(y, 6, 0, 1) - dt.timedelta(7)
    thanks = nth(y, 11, 3, 4)
    D = dt.date
    return {D(y, 1, 1), nth(y, 1, 0, 3), nth(y, 2, 0, 3), easter(y), memorial, D(y, 6, 19), D(y, 7, 4), nth(y, 9, 0, 1),
            nth(y, 10, 0, 2), D(y, 11, 11), thanks, thanks + dt.timedelta(1), D(y, 12, 24), D(y, 12, 25), D(y, 12, 26), D(y, 12, 31)}


def ordinary_week(start):
    """No public holiday in the run's own week, the week its pages show."""
    off = holidays(start.year) | holidays(start.year + 1)
    return all(start + dt.timedelta(i) not in off for i in range(8))


def run_date(run_id):
    return dt.date.fromisoformat(run_id[:10])


def pick_runs(ids, today, n=RUNS):
    """The newest [n] runs from ordinary weeks, no older than about four months."""
    ids = sorted({i for i in ids if re.match(r"\d{4}-\d\d-\d\d-", i)}, reverse=True)
    return [i for i in ids if ordinary_week(run_date(i)) and 0 <= (today - run_date(i)).days <= 120][:n]


US = (-180.0, 17.0, -64.0, 72.0)
_COORD = re.compile(rb'"coordinates":\s*\[\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)')
_FREE = re.compile(r"creative ?commons ?(zero|0)|cc-?0|united states government work|public domain", re.I)


def read_run(path, date):
    """(places in the US with their hours, places per chain, stations that say whether they sell ethanol-free gas,
    those per chain) from one run's zip."""
    out, counts = [], collections.Counter()
    free, free_counts = [], collections.Counter()
    skipped = collections.Counter()
    with zipfile.ZipFile(path) as z:
        for info in z.infolist():
            if not info.filename.endswith("json") or not info.file_size:
                continue
            first = True
            with z.open(info) as fh:
                for raw in fh:
                    if first:
                        first = False
                        m = re.search(rb'"license":\s*"([^"]*)"', raw[:5000])
                        # The collection is CC0; a few feeds in it carry the publisher's own terms. Leave those out.
                        if m and not _FREE.search(m[1].decode("utf-8", "replace")):
                            skipped[m[1].decode("utf-8", "replace")] += 1
                            break
                    if b'"opening_hours"' not in raw and b'"fuel:ethanol_free"' not in raw and b'"fuel:e0"' not in raw:
                        continue
                    m = _COORD.search(raw)
                    if not m:
                        continue
                    lon, lat = float(m[1]), float(m[2])
                    if not (US[0] <= lon <= US[2] and US[1] <= lat <= US[3]):
                        continue
                    i = raw.find(b'{"type": "Feature",')
                    if i < 0:
                        i = raw.find(b'{"type":"Feature",')
                    if i < 0:
                        continue
                    try:
                        f, _ = json.JSONDecoder().raw_decode(raw[i:].decode("utf-8"))
                    except ValueError:
                        continue
                    t = f.get("properties") or {}
                    kind = kind_of(t)
                    if t.get("end_date") or t.get("opening_date") or t.get("addr:country") not in (None, "", "US"):
                        continue
                    base = {"id": f.get("id"), "s": t.get("@spider"), "p": [round(lat, 6), round(lon, 6)],
                            "n": sorted({normalize(t[x]) for x in ("name", "brand") if isinstance(t.get(x), str)} - {""}),
                            "w": t.get("brand:wikidata"), "d": date}
                    e0 = sells_e0(t)
                    if e0 is not None:
                        free_counts[t.get("@spider")] += 1
                        name = next((t[x] for x in ("brand", "name") if isinstance(t.get(x), str) and t[x]), "")
                        free.append({**base, "e0": e0, "name": name, "addr": address_of(t)})
                    if kind and parse(t.get("opening_hours"), None):
                        counts[t.get("@spider")] += 1
                        out.append({**base, "k": kind, "h": t["opening_hours"]})
    if skipped:
        print(f"{date}: left out feeds with their own license terms: {dict(skipped)}")
    return out, counts, free, free_counts


def merge_runs(runs, what="places with hours"):
    """runs: [(places, counts per chain)], newest first. A place missing from a newer run is taken as gone, unless its
    chain clearly broke there."""
    out, have = [], set()
    for i, (places, counts) in enumerate(runs):
        newer = [c for _, c in runs[:i]]
        used = 0
        for p in places:
            if p["id"] in have:
                continue
            if newer and max(c[p["s"]] for c in newer) >= BROKEN * counts[p["s"]]:
                continue
            have.add(p["id"])
            out.append(p)
            used += 1
        print(f"run {i}: {len(places):,} US {what}, {used:,} used")
    return out


def load_run(run):
    fd, path = tempfile.mkstemp(suffix=".zip")
    os.close(fd)
    try:
        subprocess.run(["curl", "-sfL", "--retry", "5", "--retry-all-errors", run["output_url"], "-o", path], check=True)
        return read_run(path, run["run_id"][:10])
    finally:
        os.remove(path)


def chains(args):
    body = subprocess.run(["curl", "-sfL", "--retry", "5", "--retry-all-errors", HISTORY], check=True, capture_output=True).stdout
    runs = {r["run_id"]: r for r in json.loads(body) if r.get("output_url")}
    today = dt.date.fromisoformat(args.today) if args.today else dt.datetime.now(dt.timezone.utc).date()
    ids = pick_runs(runs, today)
    # What a station sells doesn't change over a holiday, so the newest runs count for ethanol-free gas.
    fuel_ids = sorted((i for i in runs if re.match(r"\d{4}-\d\d-\d\d-", i) and (today - run_date(i)).days <= 120), reverse=True)[:FUEL_RUNS]
    print("runs:", ids, "for ethanol-free gas:", fuel_ids)
    if not ids:
        sys.exit("No All The Places run from an ordinary week in the last four months")
    with concurrent.futures.ProcessPoolExecutor(3) as ex:
        need = sorted({*ids, *fuel_ids}, reverse=True)
        read = dict(zip(need, ex.map(load_run, [runs[i] for i in need])))
    places = merge_runs([read[i][:2] for i in ids])
    free = merge_runs([read[i][2:] for i in fuel_ids], "stations that say yes or no to ethanol-free gas")
    if len(places) < 100_000:
        sys.exit(f"Only {len(places):,} places: All The Places looks broken, not using it")
    with gzip.open(args.out, "wt", encoding="utf-8") as f:
        for p in places + free:
            f.write(json.dumps(p, ensure_ascii=False, separators=(",", ":")) + "\n")
    print(f"{len(places):,} places written")
    for s, n in collections.Counter(p["s"] for p in free if p["e0"]).most_common():
        print(f"  ethanol-free, {s}: {n:,} of {sum(p['s'] == s for p in free):,} stations")


# ---------------------------------------------------------------- ethanol-free gasoline

def sells_e0(tags):
    """True / False when the tags say whether ethanol-free gasoline is sold, None when they don't."""
    said = {str(tags[k]).strip().lower() for k in ("fuel:ethanol_free", "fuel:e0") if tags.get(k)} - {"unknown"}
    return said != {"no"} if said else None


def inside(p, rings):
    """Whether a point is in the state's outline (Geofabrik's, which reaches a little past the line)."""
    def hit(ring):
        odd = False
        for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]):
            if (y1 > p[0]) != (y2 > p[0]) and p[1] < (x2 - x1) * (p[0] - y1) / (y2 - y1) + x1:
                odd = not odd
        return odd
    return any(hit(r) for hole, r in rings if not hole) and not any(hit(r) for hole, r in rings if hole)


def ethanol_free(osm, chain, rings):
    """Rows (lat, lon, name, address, source, date) for the stations that sell it. A chain listing is put on the map's
    own station when it's the same place; one the map doesn't have keeps the chain's spot, name and address."""
    stations = [o for o in osm if o["k"] == ("amenity", "fuel")]
    cells = collections.defaultdict(list)
    for i, o in enumerate(stations):
        cells[(int(o["p"][0] * 200), int(o["p"][1] * 200))].append(i)
    says, rows, pairs = {}, [], []
    for j, c in enumerate(chain):
        cy, cx = int(c["p"][0] * 200), int(c["p"][1] * 200)
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                for i in cells.get((cy + dy, cx + dx), ()):
                    d = meters(stations[i]["p"], c["p"])
                    if same_place(stations[i], c, d):
                        pairs.append((d, i, j))
    placed = set()
    for d, i, j in sorted(pairs):
        if i not in says and j not in placed:
            says[i] = chain[j]
            placed.add(j)
    for i, o in enumerate(stations):
        c = says.get(i)
        # The chain's own page is read every week or so; a map tag newer than that is rare.
        if c["e0"] if c else o["e0"]:
            rows.append((round(o["p"][0], 6), round(o["p"][1], 6), o["name"], o["addr"], SRC_CHAIN if c else SRC_OSM, c["d"] if c else None))
    alone = {(c["p"][0], c["p"][1]): c for j, c in enumerate(chain) if j not in placed and c["e0"]}
    rows += [(c["p"][0], c["p"][1], c["name"], c["addr"], SRC_CHAIN, c["d"]) for c in alone.values() if c["name"] and inside(c["p"], rings)]
    return sorted(set(rows), key=str)


# ---------------------------------------------------------------- free public parking

PARKING_KINDS = {"street_side": "Street parking", "lane": "Street parking", "on_kerb": "Street parking", "half_on_kerb": "Street parking",
                 "shoulder": "Roadside parking", "layby": "Roadside pull-off", "multi-storey": "Parking garage",
                 "underground": "Underground parking", "rooftop": "Rooftop parking"}
NO_LIMIT, SOME_LIMIT = 0, -1
# "Metered 8am-5pm", "Permit required", "Pay-to-Park": the free text says otherwise than the tags.
_NOT_FREE = re.compile(r"\b(?:meter(?:ed|s)?|permits?|decals?|pay|paid|pay-by-plate|fees?|resident\w*|employees?|tenants?|customers?|guests?)\b", re.I)


def is_free_public(t):
    """Free and open to everyone with a car, at any hour, going by the tags."""
    if t.get("amenity") != "parking" or t.get("fee") not in ("no", "free") or t.get("access") not in ("yes", "public", "permissive"):
        return False
    # Free or open only at some hours, or with a price: not something to promise.
    if t.get("fee:conditional") or t.get("access:conditional") or t.get("charge"):
        return False
    if any(t.get(k) in ("no", "private", "permit", "customers") for k in ("motorcar", "motor_vehicle", "vehicle")):
        return False
    if any(t.get(k) == "yes" for k in ("disused", "abandoned", "construction")) or t.get("operational_status") == "closed":
        return False
    whole = spaces(t.get("capacity"))
    if whole and whole in (spaces(t.get("capacity:" + k)) for k in ("disabled", "charging", "hgv", "bus", "motorcycle")):
        return False  # every space is set aside
    return not any(_NOT_FREE.search(t.get(k, "")) for k in ("description", "note"))


def spaces(v):
    return int(v) if re.fullmatch(r"[1-9]\d{0,4}", str(v or "").strip()) else None


def stay_minutes(t):
    """The longest stay in minutes, NO_LIMIT, SOME_LIMIT when there is one the app can't put in words, None when it isn't tagged."""
    v, some = t.get("maxstay", "").strip().lower(), t.get("maxstay:conditional")
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(minutes?|mins?|hours?|hrs?|h|days?|weeks?)", v)
    if m and float(m[1]) > 0:
        unit = {"m": 1, "h": 60, "d": DAY, "w": 7 * DAY}[m[2][0]]
        return round(float(m[1]) * unit)
    if some or v not in ("", "no", "none", "unlimited"):
        return SOME_LIMIT
    return NO_LIMIT if v else None


def parking_hours(text):
    """The week in the app's form, "daylight", "limited" when there are hours the app can't read, None when none are tagged."""
    if not text:
        return None
    if re.fullmatch(r"(?:Mo-Su )?(?:sunrise|dawn) ?- ?(?:sunset|dusk)", text.strip()):
        return "daylight"
    week = parse(text, [])
    return week_text(week) if week else "limited"


def free_parking(path):
    """Rows (lat, lon, name, address, kind, spaces, longest stay, hours)."""
    seen, rows = set(), set()
    for t, _, (lat, lon) in read_features(path):
        key = (t.get("@type"), str(t.get("@id")))
        if not is_free_public(t) or key in seen:
            continue
        seen.add(key)  # a closed way can come out as a line and as an area
        rows.add((round(lat, 6), round(lon, 6), t.get("name", ""), address_of(t), PARKING_KINDS.get(t.get("parking"), "Parking lot"),
                  spaces(t.get("capacity")), stay_minutes(t), parking_hours(t.get("opening_hours"))))
    return sorted(rows, key=str)


# ---------------------------------------------------------------- one state

def read_poly(path):
    rings, ring, hole = [], None, False
    for line in open(path, encoding="utf-8").read().splitlines()[1:]:
        p = line.split()
        if len(p) == 1 and p[0] != "END":
            ring, hole = [], p[0].startswith("!")
        elif p == ["END"]:
            if ring:
                rings.append((hole, ring))
            ring = None
        elif len(p) == 2 and ring is not None:
            ring.append((float(p[0]), float(p[1])))
    return rings


def bounds(rings):
    xs = [x for _, r in rings for x, _ in r]
    ys = [y for _, r in rings for _, y in r]
    return min(ys), min(xs), max(ys), max(xs)


def meters(a, b):
    return 111320 * math.hypot(a[0] - b[0], (a[1] - b[1]) * math.cos(math.radians(a[0])))


def same_place(o, c, d):
    if o["w"] and c["w"]:
        return o["w"] == c["w"] and d <= 250
    return d <= 200 and any(x == y or (min(len(x), len(y)) >= 5 and (x.startswith(y) or y.startswith(x))) for x in o["n"] for y in c["n"])


def match(osm, chain):
    """Pairs each OpenStreetMap place with a chain listing: same kind first, then nearest; one listing goes to one
    place of a kind (a store's hours may also stand in for its pumps)."""
    cells = collections.defaultdict(list)
    for j, c in enumerate(chain):
        cells[(int(c["p"][0] * 200), int(c["p"][1] * 200))].append(j)
    pairs = []
    for i, o in enumerate(osm):
        cy, cx = int(o["p"][0] * 200), int(o["p"][1] * 200)
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                for j in cells.get((cy + dy, cx + dx), ()):
                    c = chain[j]
                    f = fits(o["k"], tuple(c["k"]))
                    if f is None or (f == 1 and not (o["w"] and o["w"] == c["w"])):
                        continue
                    d = meters(o["p"], c["p"])
                    if same_place(o, c, d):
                        pairs.append((f, d, i, j))
    got, used = {}, set()
    for f, d, i, j in sorted(pairs):
        if i not in got and (j, osm[i]["k"]) not in used:
            got[i] = chain[j]
            used.add((j, osm[i]["k"]))
    return got


SRC_OSM, SRC_CHAIN, SRC_BOTH = 0, 1, 2


def iso_day(v):
    m = re.match(r"^(\d{4}-\d\d-\d\d)", str(v or "").strip())
    if not m:
        return None
    try:
        day = dt.date.fromisoformat(m[1])
    except ValueError:
        return None
    return m[1] if day <= dt.datetime.now(dt.timezone.utc).date() else None


def edit_day(ts):
    """osmium writes the last edit in seconds or as ISO text, depending on its version."""
    if str(ts).isdigit():
        return time.strftime("%Y-%m-%d", time.gmtime(int(ts)))
    return iso_day(ts)


def choose(osm_week, checked, edited, chain_week, read):
    """(week, source, date or None) by the rule at the top of this file."""
    if osm_week is None and chain_week is None:
        return None, SRC_OSM, None
    if chain_week is None:
        return osm_week, SRC_OSM, checked
    if osm_week is None or osm_week == chain_week:
        return chain_week, SRC_CHAIN, read
    if checked:
        return (osm_week, SRC_OSM, checked) if checked > read else (chain_week, SRC_CHAIN, read)
    if edited and edited < read:
        return chain_week, SRC_CHAIN, read
    return strictest(osm_week, chain_week), SRC_BOTH, None


def label_of(kind):
    known = POI_LABELS.get(kind)
    return known[0] if known else tidy(kind[1])


def read_places(path):
    seen, out = set(), []
    for tags, _, p in read_features(path):
        kind = kind_of(tags)
        name = tags.get("name") or tags.get("brand")
        if not kind or not name:
            continue
        text = tags.get("opening_hours")
        if not expected(kind) and not text:
            continue
        key = (tags.get("@type"), str(tags.get("@id")))
        if key[1] != "None" and key in seen:
            continue  # a closed way can come out as a line and as an area
        seen.add(key)
        out.append({"k": kind, "p": p, "name": name, "w": tags.get("brand:wikidata"),
                    "n": {normalize(tags[x]) for x in ("name", "brand") if tags.get(x)} - {""},
                    "week": parse(text, []), "text": text, "addr": address_of(tags), "e0": sells_e0(tags),
                    "checked": iso_day(tags.get("check_date:opening_hours") or tags.get("opening_hours:check_date")),
                    "edited": edit_day(tags.get("@timestamp"))})
    return out


def zone_finder():
    from timezonefinder import TimezoneFinder
    tf = TimezoneFinder(in_memory=True)
    return lambda lat, lon: tf.timezone_at(lat=lat, lng=lon)


def write(path, places, free, parking, zone_at, built):
    if os.path.exists(path):
        os.remove(path)
    db = sqlite3.connect(path)
    db.executescript("""
        PRAGMA journal_mode = OFF; PRAGMA synchronous = OFF; PRAGMA page_size = 4096;
        CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE week(id INTEGER PRIMARY KEY, hours TEXT NOT NULL);
        CREATE TABLE zone(id INTEGER PRIMARY KEY, name TEXT NOT NULL);
        CREATE TABLE place(id INTEGER PRIMARY KEY, lat REAL NOT NULL, lon REAL NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL,
                           addr TEXT NOT NULL, week INTEGER, zone INTEGER NOT NULL, src INTEGER NOT NULL, date TEXT);
        CREATE TABLE ethanol_free(lat REAL NOT NULL, lon REAL NOT NULL, name TEXT NOT NULL, addr TEXT NOT NULL,
                                  src INTEGER NOT NULL, date TEXT);
        CREATE TABLE free_parking(lat REAL NOT NULL, lon REAL NOT NULL, name TEXT NOT NULL, addr TEXT NOT NULL, kind TEXT NOT NULL,
                                  spaces INTEGER, stay INTEGER, hours TEXT);
    """)
    weeks, zones, rows = {}, {}, []
    for o in places:
        lat, lon = o["p"]
        w = None if o["final"] is None else weeks.setdefault(week_text(o["final"]), len(weeks) + 1)
        z = zones.setdefault(zone_at(lat, lon) or "America/New_York", len(zones) + 1)
        rows.append((round(lat, 6), round(lon, 6), o["name"], label_of(o["k"]), o["addr"], w, z, o["src"], o["date"]))
    # The same place mapped twice on one spot: keep one, with hours if either has them.
    rows.sort(key=lambda r: (r[:4], r[5] is None))
    rows = [r for i, r in enumerate(rows) if i == 0 or r[:4] != rows[i - 1][:4]]
    db.executemany("INSERT INTO week VALUES (?,?)", [(i, t) for t, i in weeks.items()])
    db.executemany("INSERT INTO zone VALUES (?,?)", [(i, t) for t, i in zones.items()])
    db.executemany("INSERT INTO place(lat, lon, name, kind, addr, week, zone, src, date) VALUES (?,?,?,?,?,?,?,?,?)", rows)
    db.executemany("INSERT INTO ethanol_free VALUES (?,?,?,?,?,?)", free)
    db.executemany("INSERT INTO free_parking VALUES (?,?,?,?,?,?,?,?)", parking)
    db.execute("CREATE INDEX free_parking_lat ON free_parking(lat)")
    db.execute("CREATE INDEX place_lat ON place(lat)")
    db.executemany("INSERT INTO meta VALUES (?,?)", [("format", "1"), ("built", built), ("rows", str(len(rows)))])
    db.commit()
    db.execute("VACUUM")
    db.close()


def state(args, zone_at=None):
    osm = read_places(args.osm)
    rings = read_poly(args.poly)
    s, w, n, e = bounds(rings)
    chain, chain_free = [], []
    with gzip.open(args.chains, "rt", encoding="utf-8") as f:
        for line in f:
            c = json.loads(line)
            if s - 0.01 <= c["p"][0] <= n + 0.01 and w - 0.01 <= c["p"][1] <= e + 0.01:
                (chain_free if "e0" in c else chain).append(c)
    got = match(osm, chain)
    how = collections.Counter()
    for i, o in enumerate(osm):
        c = got.get(i)
        o["final"], o["src"], o["date"] = choose(o["week"], o["checked"], o["edited"], parse(c["h"], None) if c else None, c["d"] if c else None)
        both = o["week"] is not None and c is not None
        how["no hours" if o["final"] is None and not both else "conflict, not listed" if o["final"] is None else
            ("both, " if both else "one source, ") + ("OpenStreetMap", "chain page", "strictest of both")[o["src"]] + (" dated" if o["date"] else " undated")] += 1
    free = ethanol_free(osm, chain_free, rings)
    parking = free_parking(args.osm)
    write(args.out, osm, free, parking, zone_at or zone_finder(), dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d"))
    total, listed = len(osm), sum(o["final"] is not None for o in osm)
    print(f"{total:,} places, {listed:,} with hours ({100 * listed / max(1, total):.0f}%), {os.path.getsize(args.out) / 1e6:.1f} MB")
    src = collections.Counter(r[4] for r in free)
    print(f"  ethanol-free gas: {len(free):,} stations ({src[SRC_CHAIN]:,} from chain pages, {src[SRC_OSM]:,} from OpenStreetMap)")
    print(f"  free public parking: {len(parking):,}")
    for k, v in how.most_common():
        print(f"  {k}: {v:,}")
    per = collections.defaultdict(lambda: [0, 0])
    for o in osm:
        r = per[label_of(o["k"])]
        r[0] += 1
        r[1] += o["final"] is not None
    for k, (a, b) in sorted(per.items(), key=lambda x: -x[1][0])[:15]:
        print(f"  {k}: {b:,} of {a:,} ({100 * b / a:.0f}%)")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("chains")
    c.add_argument("--out", required=True)
    c.add_argument("--today")
    st = sub.add_parser("state")
    for a in ("--osm", "--poly", "--chains", "--out"):
        st.add_argument(a, required=True)
    args = ap.parse_args()
    (chains if args.cmd == "chains" else state)(args)


if __name__ == "__main__":
    main()
