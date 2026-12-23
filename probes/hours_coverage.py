#!/usr/bin/env python3
"""Counts how many places in one state have opening hours, in OpenStreetMap and All The Places.

Prints tables only and publishes nothing.

Usage: hours_coverage.py region.poly osm.geojsonseq atp-new.zip [atp-old.zip]
"""
import collections
import json
import math
import re
import statistics
import sys
import time
import zipfile

DAYS = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]
BIN = 5  # minutes
DAY_BINS = 1440 // BIN
GROUPS = ["Gas stations", "Restaurants", "Fast food", "Cafes", "Convenience stores", "Groceries",
          "Auto parts, repair, tires", "Hardware stores", "Pharmacies", "Other stores"]
SHOPS = {"convenience": "Convenience stores", "supermarket": "Groceries", "grocery": "Groceries",
         "car_parts": "Auto parts, repair, tires", "car_repair": "Auto parts, repair, tires", "tyres": "Auto parts, repair, tires",
         "hardware": "Hardware stores", "doityourself": "Hardware stores", "chemist": "Pharmacies"}
AMENITIES = {"fuel": "Gas stations", "restaurant": "Restaurants", "fast_food": "Fast food", "cafe": "Cafes", "pharmacy": "Pharmacies"}


def group_of(tags):
    a = AMENITIES.get(tags.get("amenity"))
    if a:
        return a
    s = tags.get("shop")
    return SHOPS.get(s, "Other stores") if s and s not in ("no", "vacant") else None


def read_poly(path):
    rings, ring = [], None
    for line in open(path).read().splitlines()[1:]:
        p = line.split()
        if len(p) == 1 and p[0] != "END":
            ring = []
            hole = p[0].startswith("!")
        elif p == ["END"]:
            if ring:
                rings.append((hole, ring))
            ring = None
        elif len(p) == 2 and ring is not None:
            ring.append((float(p[0]), float(p[1])))
    return rings


def in_ring(ring, x, y):
    inside, j = False, len(ring) - 1
    for i in range(len(ring)):
        (xi, yi), (xj, yj) = ring[i], ring[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def in_poly(rings, x, y):
    return any(in_ring(r, x, y) for h, r in rings if not h) and not any(in_ring(r, x, y) for h, r in rings if h)


def flat(c):
    if c and isinstance(c[0], (int, float)):
        yield c
    else:
        for x in c or ():
            yield from flat(x)


def centre(geom):
    pts = list(flat((geom or {}).get("coordinates")))
    if not pts:
        return None
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2


RULE = re.compile(r"^(?:((?:(?:Mo|Tu|We|Th|Fr|Sa|Su|PH|SH)(?:-(?:Mo|Tu|We|Th|Fr|Sa|Su))?,? ?)+) )?(.+)$")


def parse(text):
    """A week as a list of 7 sets of open 5-minute bins (None = day not stated), or None if not a plain weekly rule."""
    text = text.strip()
    if text.lower() == "24/7":
        return [set(range(DAY_BINS)) for _ in DAYS]
    week = [None] * 7
    text = re.sub(r",\s*(?=(?:Mo|Tu|We|Th|Fr|Sa|Su|PH)[^;]*\d\d?:)(?<=\d,)", ";", text)
    text = re.sub(r"(?<=\d), (?=(?:Mo|Tu|We|Th|Fr|Sa|Su|PH))", ";", text)
    spill = []
    for rule in filter(None, (r.strip() for r in text.split(";"))):
        m = RULE.match(rule)
        if not m:
            return None
        sel, times = m.group(1), m.group(2).strip()
        days = set()
        if sel:
            for part in re.split(r"[, ]+", sel.strip()):
                if part in ("PH", "SH", ""):
                    continue
                a, _, b = part.partition("-")
                i, j = DAYS.index(a), DAYS.index(b or a)
                days.update((i + k) % 7 for k in range((j - i) % 7 + 1))
            if not days:
                continue  # holidays only
        else:
            days = set(range(7))
        if times.lower() in ("off", "closed"):
            for d in days:
                week[d] = set()
            continue
        spans = []
        for t in re.split(r",\s*", times):
            m = re.fullmatch(r"(\d\d?):(\d\d)\s*-\s*(\d\d?):(\d\d)", t)
            if not m:
                return None
            h1, m1, h2, m2 = map(int, m.groups())
            a, b = (h1 * 60 + m1) // BIN, round((h2 * 60 + m2) / BIN)
            if b <= a:
                b += DAY_BINS
            if a > DAY_BINS or b > 2 * DAY_BINS:
                return None
            spans.append((a, b))
        for d in days:
            if week[d] is None:
                week[d] = set()
            for a, b in spans:
                week[d].update(range(a, min(b, DAY_BINS)))
                if b > DAY_BINS:
                    spill.append(((d + 1) % 7, b - DAY_BINS))
    if all(w is None for w in week):
        return None
    for d, n in spill:
        week[d] = (week[d] or set()) | set(range(n))
    return week


def differ_minutes(a, b):
    """Minutes per week that two parsed weeks disagree."""
    return sum(len((x or set()) ^ (y or set())) for x, y in zip(a, b)) * BIN


def norm(s):
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def read_osm(path, rings):
    out = []
    for line in open(path, encoding="utf-8"):
        line = line.strip().lstrip("\x1e")
        if not line:
            continue
        f = json.loads(line)
        t = f["properties"]
        g = group_of(t)
        p = centre(f.get("geometry"))
        if g and p and in_poly(rings, *p):
            out.append({"g": g, "p": p, "t": t, "id": f"{t.get('@type')}{t.get('@id')}"})
    # A closed way can come out as a line and an area: keep one.
    return list({o["id"]: o for o in out}.values())


def read_atp(path, rings, stats):
    xs = [x for _, r in rings for x, _ in r]
    ys = [y for _, r in rings for _, y in r]
    box = (min(xs), min(ys), max(xs), max(ys))
    near = re.compile(rb'"coordinates":\s*\[\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)')
    out = []
    z = zipfile.ZipFile(path)
    for info in z.infolist():
        if not info.filename.endswith("json") or not info.file_size:
            continue
        head = b""
        with z.open(info) as fh:
            for raw in fh:
                if not head:
                    head = raw[:4000]
                if b'"@spider"' not in raw:
                    continue
                stats["lines"] += 1
                m = near.search(raw)
                if m:
                    x, y = float(m[1]), float(m[2])
                    if not (box[0] <= x <= box[2] and box[1] <= y <= box[3]):
                        continue
                elif b'"addr:state": "VA"' not in raw and b'"addr:state":"VA"' not in raw:
                    continue
                s = raw.strip().rstrip(b",")
                i = s.find(b'{"type": "Feature",') if not s.startswith(b'{"type": "Feature",') else 0
                try:
                    f = json.loads(s[max(i, 0):])
                except ValueError:
                    try:
                        f = json.loads(s[max(i, 0):].rstrip(b"]}") + b"}}")
                    except ValueError:
                        stats["bad"] += 1
                        continue
                t = f.get("properties") or {}
                g = group_of(t)
                if not g:
                    continue
                if t.get("end_date") or t.get("opening_date"):
                    stats["closed or not open yet"] += 1
                    continue
                p = centre(f.get("geometry"))
                if not p:
                    stats["Virginia, no position"] += 1
                    continue
                if in_poly(rings, *p):
                    out.append({"g": g, "p": p, "t": t, "id": f.get("id")})
        if b"dataset_attributes" in head:
            m = re.search(rb'"license[^"]*":\s*"([^"]*)"', head)
            if m:
                stats["license " + m[1].decode()] += 1
    return out


def dist(a, b):
    k = math.cos(math.radians(a[1]))
    return 111320 * math.hypot((a[0] - b[0]) * k, a[1] - b[1])


def same_place(o, a, d):
    """Conservative: same kind of place is checked by the caller."""
    ob, ab = o["t"].get("brand:wikidata"), a["t"].get("brand:wikidata")
    if ob and ab:
        return ob == ab and d <= 250
    names_o = {norm(o["t"].get(k)) for k in ("name", "brand")} - {""}
    names_a = {norm(a["t"].get(k)) for k in ("name", "brand")} - {""}
    return d <= 200 and any(x == y or (min(len(x), len(y)) >= 5 and (x.startswith(y) or y.startswith(x)))
                            for x in names_o for y in names_a)


def year(ts):
    """osmium writes timestamps as seconds or as ISO text, depending on its version."""
    return str(time.gmtime(int(ts)).tm_year) if str(ts).isdigit() else str(ts)[:4]


def pct(a, b):
    return f"{a:,} ({100 * a / b:.0f}%)" if b else "-"


def main():
    rings = read_poly(sys.argv[1])
    osm = read_osm(sys.argv[2], rings)
    stats = collections.Counter()
    atp = read_atp(sys.argv[3], rings, stats)
    print("ATP reading:", dict(stats))
    hours = lambda x: (x["t"].get("opening_hours") or "").strip()

    cells = collections.defaultdict(list)
    for a in atp:
        cells[(a["g"], int(a["p"][0] * 200), int(a["p"][1] * 200))].append(a)
    # Each ATP place is used once, nearest pair first.
    pairs = []
    for i, o in enumerate(osm):
        cx, cy = int(o["p"][0] * 200), int(o["p"][1] * 200)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for a in cells.get((o["g"], cx + dx, cy + dy), ()):
                    d = dist(o["p"], a["p"])
                    if same_place(o, a, d):
                        pairs.append((not hours(a), d, i, id(a), a))
    pairs.sort(key=lambda p: p[:4])
    used = set()
    for _, d, i, k, a in pairs:
        if "m" not in osm[i] and k not in used:
            osm[i]["m"] = a
            used.add(k)

    named = [o for o in osm if o["t"].get("name") or o["t"].get("brand")]
    print(f"\nOSM: {len(osm):,} places, {len(named):,} with a name or brand (tables below use these)")
    print("\n| Kind | OSM places | OSM hours | ATP match | gained from ATP | either source | ATP listings | ATP with hours | ATP w/ hours not in OSM |")
    print("|---|---|---|---|---|---|---|---|---|")
    for g in GROUPS + ["ALL"]:
        O = [o for o in named if g in (o["g"], "ALL")]
        A = [a for a in atp if g in (a["g"], "ALL")]
        h = sum(1 for o in O if hours(o))
        gain = sum(1 for o in O if not hours(o) and "m" in o and hours(o["m"]))
        extra = sum(1 for a in A if hours(a) and id(a) not in used)
        print(f"| {g} | {len(O):,} | {pct(h, len(O))} | {pct(sum('m' in o for o in O), len(O))} | {pct(gain, len(O))} | {pct(h + gain, len(O))} | {len(A):,} | {pct(sum(bool(hours(a)) for a in A), len(A))} | {extra:,} |")

    print("\n== Chain or independent (OSM brand tag)")
    for g in GROUPS + ["ALL"]:
        for label, want in (("chain", True), ("independent", False)):
            O = [o for o in named if g in (o["g"], "ALL") and bool(o["t"].get("brand") or o["t"].get("brand:wikidata")) == want]
            h = sum(1 for o in O if hours(o))
            e = sum(1 for o in O if hours(o) or ("m" in o and hours(o["m"])))
            print(f"{g:28} {label:12} {len(O):6,}  OSM {pct(h, len(O)):>14}  either {pct(e, len(O)):>14}")

    print("\n== Can a plain weekly parser read them?")
    for label, L in (("OSM", named), ("ATP", atp)):
        W = [(hours(x), parse(hours(x))) for x in L if hours(x)]
        ok = [w for _, w in W if w]
        print(label, "readable", pct(len(ok), len(W)), "| all 7 days stated", pct(sum(all(d is not None for d in w) for w in ok), len(ok)))
        print("  not readable:", collections.Counter(s for s, w in W if not w).most_common(8))

    print("\n== Do the sources agree where both have hours?")
    for g in GROUPS + ["ALL"]:
        D = []
        for o in named:
            if g in (o["g"], "ALL") and hours(o) and "m" in o and hours(o["m"]):
                a, b = parse(hours(o)), parse(hours(o["m"]))
                if a and b:
                    D.append(differ_minutes(a, b))
        if D:
            print(f"{g:28} {len(D):5,} pairs  same {pct(sum(d == 0 for d in D), len(D))}  within 1 h/week {pct(sum(d <= 60 for d in D), len(D))}  over 7 h/week {pct(sum(d > 420 for d in D), len(D))}  median {statistics.median(D)} min")

    print("\n== OSM: year the place (not its hours) was last edited, for places with hours")
    print(sorted(collections.Counter(year(o["t"].get("@timestamp")) for o in named if hours(o)).items()))
    print("raw timestamp sample:", [o["t"].get("@timestamp") for o in named[:2]])
    checked = [o for o in named if o["t"].get("check_date:opening_hours") or o["t"].get("opening_hours:check_date")]
    print("with an hours check date:", len(checked))

    print("\n== Gas station brands")
    by = collections.defaultdict(lambda: [0, 0, 0, 0, 0])
    for o in named:
        if o["g"] == "Gas stations":
            r = by[o["t"].get("brand") or "(no brand)"]
            r[0] += 1; r[1] += bool(hours(o)); r[2] += bool(hours(o) or ("m" in o and hours(o["m"])))
    for a in atp:
        if a["g"] == "Gas stations":
            r = by[a["t"].get("brand") or "(no brand)"]
            r[3] += 1; r[4] += bool(hours(a))
    print("brand | OSM | OSM hours | either | ATP | ATP hours")
    for b, r in sorted(by.items(), key=lambda x: -max(x[1][0], x[1][3]))[:35]:
        print(b, *r, sep=" | ")
    allday = lambda L: sum(1 for x in L if (w := parse(hours(x))) and all(d is not None and len(d) >= DAY_BINS - 1 for d in w))
    for label, L in (("OSM", named), ("ATP", atp)):
        S = [x for x in L if x["g"] == "Gas stations" and hours(x)]
        print(label, "gas stations open 24 h:", pct(allday(S), len(S)))

    if len(sys.argv) > 4:
        s2 = collections.Counter()
        old = {a["id"]: a for a in read_atp(sys.argv[4], rings, s2)}
        print("\n== Older ATP run:", len(old), "places")
        both = [(old[a["id"]], a) for a in atp if a["id"] in old]
        hh = [(parse(hours(x)), parse(hours(y))) for x, y in both if hours(x) and hours(y)]
        hh = [(x, y) for x, y in hh if x and y]
        D = [differ_minutes(x, y) for x, y in hh]
        print("in both runs", len(both), "| both have hours", len(D), "| unchanged", pct(sum(d == 0 for d in D), len(D)), "| over 1 h/week different", pct(sum(d > 60 for d in D), len(D)))


if __name__ == "__main__":
    main()
