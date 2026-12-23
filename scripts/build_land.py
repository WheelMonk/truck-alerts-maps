#!/usr/bin/env python3
"""Whose land is it: public_land.pmtiles for one state, for the app's land layer and "whose land am I on?".

Source: USGS PAD-US 4.1 (Protected Areas Database of the United States, public domain,
https://doi.org/10.5066/P96WBCHS), read from the USGS Gap Analysis Project's own feature service. It holds the same
records as the state downloads on ScienceBase, which answers 404 for hours at a time. The parts used here are land
that agencies own ("fee"), military and tribal land, special areas inside them (wilderness, monuments) and
conservation easements on private land. The outer "proclamation" boundaries of forests and parks are left out: they
take in a lot of private land.

The output is vector tiles, layer "land". The app draws them and also reads the zoom 12 tile (about 2 m precision)
under a point to say whose land it is, so the map and the spoken answer always agree. Per shape:
  c  "own" land held by an agency, tribe or land trust; "in" a special area on top of it (wilderness...);
     "ease" private land with an easement
  g  who manages it, for the color: usfs blm nps fws mil fed trib state local trust
  n  name (left out for easements and private farms: they're often people's names)
  m, o, d, a  PAD-US codes: manager, owner (only if different), designation, access (OA open, RA restricted,
     XA closed, UK unknown)
  l  the local agency's own name, where the code only says "county", "city" or "unknown"

Usage: build_land.py fetch --state virginia --work work
       build_land.py clean --state virginia --work work --out land.geojsonseq
       build_land.py tiles --in land.geojsonseq --out public_land.pmtiles
Needs curl, tippecanoe and Python's shapely. Test: python3 scripts/test_build_land.py
"""
import argparse
import collections
import json
import math
import os
import random
import re
import subprocess
import sys
import time

SERVICE = ("https://services.arcgis.com/v01gqwM5QqNysAAi/ArcGIS/rest/services/Protection_Mechanism_Category_PADUS"
           "/FeatureServer/0")
LAYER = "PADUS4_1ProtMechCat"  # names the PAD-US version; a new one must be looked at before it's used
WANTED = "State_Nm='{}' AND FeatClass<>'Marine' AND (Des_Tp IS NULL OR Des_Tp<>'PROC')"
FIELDS = ["FeatClass", "Category", "Own_Type", "Own_Name", "Loc_Own", "Mang_Type", "Mang_Name", "Loc_Mang", "Des_Tp", "Unit_Nm",
          "Loc_Nm", "Pub_Access", "GIS_Acres"]
ZOOM = 12
BATCH = 200
PAUSE = 2  # seconds between requests: the service allows 60 a minute from everyone together
CODES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA", "colorado": "CO",
    "connecticut": "CT", "delaware": "DE", "district-of-columbia": "DC", "florida": "FL", "georgia": "GA",
    "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS", "kentucky": "KY",
    "louisiana": "LA", "maine": "ME", "maryland": "MD", "massachusetts": "MA", "michigan": "MI", "minnesota": "MN",
    "mississippi": "MS", "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV", "new-hampshire": "NH",
    "new-jersey": "NJ", "new-mexico": "NM", "new-york": "NY", "north-carolina": "NC", "north-dakota": "ND",
    "ohio": "OH", "oklahoma": "OK", "oregon": "OR", "pennsylvania": "PA", "rhode-island": "RI",
    "south-carolina": "SC", "south-dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT",
    "virginia": "VA", "washington": "WA", "west-virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
}

FEDERAL = {"USFS": "usfs", "BLM": "blm", "NPS": "nps", "FWS": "fws", "DOD": "mil", "TVA": "fed", "USBR": "fed", "USACE": "fed",
           "DOE": "fed", "NRCS": "fed", "ARS": "fed", "NOAA": "fed", "BPA": "fed", "OTHF": "fed", "BOEM": "fed", "BIA": "trib"}
STATE = {"SPR", "SDC", "SLB", "SFW", "SDNR", "SDOL", "OTHS", "VI", "AS", "GU", "MP", "PR"}
LOCAL = {"REG", "RWD", "CITY", "CNTY", "UNKL"}
VAGUE = {"", "UNK", "DESG", "OTHR", "JNT"}
TYPE_GROUP = {"FED": "fed", "TRIB": "trib", "STAT": "state", "TERR": "state", "DIST": "local", "LOC": "local", "NGO": "trust", "PVT": "trust"}
FARMS = {"PRAN", "PAGR", "PFOR"}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def text(v):
    s = re.sub(r"\s+", " ", "" if v is None else str(v)).strip()
    return "" if re.fullmatch(r"(?i)|unk|unknown.*|none|null|n/?a|not (applicable|designated|available)|\W+", s) else s


def group_of(code):
    if code in FEDERAL:
        return FEDERAL[code]
    if code in STATE:
        return "state"
    if code in LOCAL:
        return "local"
    return {"TRIB": "trib", "NGO": "trust", "PVT": "trust"}.get(code)


def agency(p):
    """(color group, manager code, owner code or ""). A vague manager falls back on the owner, then on the kind of land."""
    m, o, d = (text(p.get(k)).upper() for k in ("Mang_Name", "Own_Name", "Des_Tp"))
    o = "" if o in VAGUE else o
    if d == "MIL":
        return "mil", m if group_of(m) else o or "DOD", o if o != m else ""
    if d == "TRIBL":
        return "trib", "TRIB", ""
    if m in VAGUE:
        m = o
    g = group_of(m) or TYPE_GROUP.get(text(p.get("Mang_Type")).upper()) or TYPE_GROUP.get(text(p.get("Own_Type")).upper())
    if not g:
        # PAD-US designation codes start with S for state, L for local and P for private land.
        g = "fed" if d in ("NP", "NF", "NG", "PUB", "NWR", "FOTH") else \
            "" if d == "SDA" else {"S": "state", "L": "local", "P": "trust"}.get(d[:1], "")
    return g or "other", m, o if o != m else ""


def local_name(p, m):
    """"City of Richmond", where the code only says "city"; skipped when it's no better than the code."""
    if m not in LOCAL | VAGUE | {"OTHS", "OTHF", "SDC", "NGO", "TRIB"}:
        return ""
    for k in ("Loc_Mang", "Loc_Own"):
        s = text(p.get(k))
        # Digits are parcel, account or census codes.
        if 4 < len(s) <= 60 and not re.search(r"(?i)unknown|_|\d|\bland$|^(city|county|state|local|private|federal|joint|regional)\b(?! (of|and))", s):
            return forward(title(s))
    return ""


def props(p):
    """The tile properties for one PAD-US record, or None to leave it out."""
    cat, d, own = text(p.get("Category")), text(p.get("Des_Tp")).upper(), text(p.get("Own_Type")).upper()
    if d in ("PROC", "OCS", "MPA") or cat == "Marine":
        return None
    name = text(p.get("Unit_Nm")) or text(p.get("Loc_Nm"))
    # Census "statistical areas" (Alaska Native villages, Oklahoma, some state tribes) only draw a line around where
    # tribe members live: whole towns and private land. Census class codes G2130 to G2170, not reservations (G2101).
    if d == "TRIBL" and re.search(r"(?i)statistical area|\b(ANVSA|OTSA|SDTSA|TDSA)\b|\bG21[3-7]\d\b",
                                  " ".join([name] + [text(p.get(k)) for k in ("Loc_Nm", "Loc_Mang", "Loc_Own")])):
        return None
    # Land a county hopes to protect isn't its land yet (Arizona lists 667,000 acres of it).
    if cat == "Fee" and re.search(r"(?i)^proposed\b", name):
        return None
    if cat == "Easement":
        g, m, _ = agency({**p, "Own_Name": "", "Own_Type": ""})
        return {"c": "ease", "g": g, "m": m, "d": d, "a": text(p.get("Pub_Access")).upper() or "UK"}
    # A designation is land of its own when PAD-US names an owner; "DESG" means a special area laid over someone's land.
    federal = text(p.get("Mang_Type")).upper() == "FED"
    over = cat not in ("Fee", "Proclamation") and d not in ("MIL", "TRIBL") and (own == "DESG" or (not own and federal))
    g, m, o = agency(p)
    out = {"c": "in" if over else "own", "g": g, "m": m, "d": d, "a": text(p.get("Pub_Access")).upper() or "UK"}
    if o and o != "DESG":
        out["o"] = o
    if g != "trust" or m == "NGO":
        loc = local_name(p, m)
        if loc:
            out["l"] = loc
    name = tidy(name)
    if d not in FARMS and len(name) > 2:
        out["n"] = name
    return out


def title(s):
    """PAD-US has some names in capitals, and some with a capital S after an apostrophe."""
    s = re.sub(r"^COT\b", "CITY OF TUCSON", s)
    if s.isupper() and len(s) > 5:
        small = ("OF", "AND", "THE", "AT", "IN", "ON", "FOR")
        s = " ".join(w.lower() if i and w in small else w.capitalize() for i, w in enumerate(s.split(" ")))
    return re.sub(r"(?<=[a-z]['’])S\b", "s", s)


def forward(s):
    """"Peoria, City of" is said "City of Peoria", and "Los Angeles, County of" is "Los Angeles County"."""
    m = re.fullmatch(r"(?i)(.+?),? (city|town|village|borough|township|county|city and county) of", s)
    if not m:
        return s
    who, kind = m.group(1), m.group(2)
    if re.search(r"(?i)\b(department|dept|division|parks|district|county)\b", who):
        return who
    return f"{who} County" if kind.lower() == "county" else f"{kind[0].upper()}{kind[1:]} of {who}"


def tidy(name):
    """The name to say, or "" when it's only a parcel number ("217-09-017B", "Loth429")."""
    digits = len(re.findall(r"\d", name))
    if digits > 3 and not re.search(r"(?i)[a-z]{3}", name) or re.fullmatch(r"(?i)[a-z]+\d+", name):
        return ""
    return title(name)[:90]


# ---------------------------------------------------------------- steps

def ask(path, tries=6, **form):
    """One answer from the service. It reports many errors with status 200, so those are checked too."""
    cmd = ["curl", "-sSf", "--compressed", "--connect-timeout", "30", "--max-time", "600", SERVICE + path]
    for k, v in form.items():
        cmd += ["--data-urlencode", f"{k}={v}"]
    busy = 0
    i = 0
    while True:
        time.sleep(PAUSE)
        try:
            d = json.loads(subprocess.run(cmd, capture_output=True, check=True).stdout)
            if "error" in d:
                # Over its limit. That says nothing about this request, so it isn't counted as a failed try.
                if d["error"].get("code") == 429 and busy < 30:
                    busy += 1
                    time.sleep(random.uniform(60, 90))
                    continue
                raise RuntimeError(d["error"])
            return d
        except Exception as e:  # noqa: BLE001 - any failure is worth another try
            if i == tries - 1:
                raise
            why = getattr(e, "stderr", b"") or str(e)[:300]
            log(f"trying again in {5 << i} s: {why}")
            time.sleep(5 << i)
            i += 1


def records(ids):
    """The records with these ids, in smaller batches when their shapes are too big for one answer."""
    try:
        d = ask("/query", tries=2 if len(ids) > 1 else 6, objectIds=",".join(map(str, ids)), outFields=",".join(["OBJECTID"] + FIELDS),
                outSR=4326, geometryPrecision=6, f="geojson")
        feats = d["features"]
        if sorted(f["properties"]["OBJECTID"] for f in feats) == sorted(ids):
            return feats
        why = f"got {len(feats)}"
    except Exception as e:  # noqa: BLE001 - a smaller batch may work
        why = type(e).__name__
    if len(ids) == 1:
        raise RuntimeError(f"record {ids[0]}: {why}")
    log(f"batch of {len(ids)}: {why}, splitting it")
    half = len(ids) // 2
    return records(ids[:half]) + records(ids[half:])


def fetch(state, work):
    os.makedirs(work, exist_ok=True)
    layer = ask("?f=json")["name"]
    if layer != LAYER:
        raise RuntimeError(f"the service now holds {layer}, not {LAYER}: check its fields and update this script")
    ids = sorted(ask("/query", where=WANTED.format(state), returnIdsOnly="true", f="json")["objectIds"] or [])
    if not ids:
        raise RuntimeError(f"{state}: no records")
    t = time.time()
    with open(os.path.join(work, f"{state}-raw.geojsonseq"), "w", encoding="utf-8") as out:
        for i in range(0, len(ids), BATCH):
            for f in records(ids[i:i + BATCH]):
                out.write(json.dumps(f, ensure_ascii=False) + "\n")
    log(f"{state}: {len(ids):,} records in {time.time() - t:.0f} s, {os.path.getsize(out.name) / 1e6:.0f} MB")


def read_state(state, work):
    with open(os.path.join(work, f"{state}-raw.geojsonseq"), encoding="utf-8") as f:
        return [json.loads(line) for line in f]


def name_key(n):
    return " ".join(w for w in re.sub(r"[^a-z0-9 ]", " ", n.lower()).split() if w not in ("the", "of", "and"))


def rank(p):
    """Which of two records of the same land to keep: a named manager, then more details."""
    return (p["m"] not in VAGUE, p["a"] != "UK", "n" in p, "l" in p)


def drop_repeats(items):
    """PAD-US often lists one park twice (from two sources). Keeps the better record of land that is the same shape,
    or has the same name and mostly the same shape. Real overlaps (a wilderness in a forest) stay."""
    from shapely import STRtree
    keep = [True] * len(items)
    shapes = [g for _, g in items]
    tree = STRtree(shapes)
    areas = [g.area for g in shapes]
    # By box first: comparing sizes and names is much cheaper than comparing big shapes.
    for i, j in zip(*tree.query(shapes)):
        if i >= j or not (keep[i] and keep[j]):
            continue
        a, b = items[i][0], items[j][0]
        if a["c"] != b["c"]:
            continue
        small, big = sorted((areas[i], areas[j]))
        ratio = small / big if big else 1
        same_name = bool(a.get("n")) and name_key(a["n"]) == name_key(b.get("n", "")) and a["g"] == b["g"]
        if a["c"] == "in" and not same_name:
            continue
        if ratio < (0.5 if same_name else 0.9):
            continue
        shared = shapes[i].intersection(shapes[j]).area
        if shared < (0.7 * small if same_name else 0.92 * big):
            continue
        keep[j if rank(a) >= rank(b) else i] = False
    return [it for it, k in zip(items, keep) if k]


def polygons(g):
    if g.is_empty:
        return []
    if g.geom_type == "Polygon":
        return [g]
    return [p for q in getattr(g, "geoms", []) for p in polygons(q)]


def clean(feats):
    from shapely import GEOSException, make_valid
    from shapely.geometry import MultiPolygon, shape
    items, stats = [], collections.Counter()
    for f in feats:
        p = props(f["properties"])
        if p is None or not f.get("geometry"):
            stats["left out"] += 1
            continue
        g = shape(f["geometry"])
        # About a meter: far finer than the data, and much faster to work with.
        g = g.simplify(1e-5)
        if not g.is_valid:
            try:
                g = make_valid(g)
            except GEOSException:  # GEOS can't repair a few shapes with rings that collapse to a line
                g = g.buffer(0)
        parts = polygons(g)
        if not parts:
            stats["no shape"] += 1
            continue
        items.append((p, MultiPolygon(parts)))
    before = len(items)
    items = drop_repeats(items)
    stats["repeats dropped"] = before - len(items)
    return items, stats


def cmd_clean(a):
    from shapely.geometry import mapping
    t = time.time()
    feats = read_state(CODES[a.state], a.work)
    log(f"read in {time.time() - t:.0f} s")
    items, stats = clean(feats)
    log(f"cleaned after {time.time() - t:.0f} s")
    with open(a.out, "w", encoding="utf-8") as f:
        for p, g in items:
            f.write(json.dumps({"type": "Feature", "properties": p, "geometry": mapping(g)}, ensure_ascii=False) + "\n")
    log(f"{a.state}: {len(feats):,} records, {len(items):,} kept; " + ", ".join(f"{k} {n:,}" for k, n in stats.items()))
    log("by kind: " + ", ".join(f"{k} {n:,}" for k, n in collections.Counter((p["c"], p["g"]) for p, _ in items).most_common()))


def tile_of(lon, lat, z=ZOOM):
    n = 1 << z
    return int((lon + 180) / 360 * n), int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n)


def check(src, tiles, most=400):
    """Looks up a point inside [most] of the shapes, the way the app does. A shape missing from the closest zoom would
    make the app say "probably private" on public land, so any miss stops the build."""
    from shapely.geometry import Point, shape
    lines = [ln for ln in open(src, encoding="utf-8")]
    random.Random(1).shuffle(lines)
    tried, missing = 0, []
    for ln in lines:
        if tried == most:
            break
        f = json.loads(ln)
        part = max(polygons(shape(f["geometry"])), key=lambda g: g.area)
        # Slivers narrower than a few tile units (about 2 m each) can vanish when the tile rounds them.
        if part.buffer(-5e-5).is_empty:
            continue
        p = part.buffer(-5e-5).representative_point()
        tried += 1
        x, y = tile_of(p.x, p.y)
        out = subprocess.run(["tippecanoe-decode", tiles, str(ZOOM), str(x), str(y)], capture_output=True, text=True, check=True).stdout
        tile = json.loads(out)
        found = tile["properties"].get("zoom") == ZOOM and any(
            g["properties"] == f["properties"] and shape(g["geometry"]).buffer(0).covers(Point(p.x, p.y))
            for layer in tile["features"] for g in layer["features"])
        if not found:
            missing.append((f["properties"], round(p.x, 5), round(p.y, 5)))
    log(f"checked {tried} shapes in the tiles, {len(missing)} missing")
    if missing:
        raise RuntimeError(f"shapes missing from the tiles: {missing[:5]}")


def cmd_tiles(a):
    # Every shape must be in the closest zoom, because the app looks up points there. Special areas and easements
    # aren't drawn, only looked up, so they're only there. (A minzoom on each shape would do that too, but tippecanoe
    # 2.49 then silently drops shapes that start at nearly the same spot; a filter doesn't.)
    only = {"land": ["any", ["==", "c", "own"], [">=", "$zoom", ZOOM]]}
    subprocess.run(["tippecanoe", "-q", "-o", a.out, "--force", "-l", "land", "-Z5", f"-z{ZOOM}", "-j", json.dumps(only),
                    "--detect-shared-borders", "--no-feature-limit", "--maximum-tile-bytes=3000000", "--drop-smallest-as-needed",
                    "--no-tiny-polygon-reduction-at-maximum-zoom", "--simplification-at-maximum-zoom=1",
                    "--name=Public land", "--attribution=USGS PAD-US 4.1", a.src], check=True)
    log(f"{a.out}: {os.path.getsize(a.out) / 1e6:.1f} MB")
    check(a.src, a.out)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for c in ("fetch", "clean"):
        s = sub.add_parser(c)
        s.add_argument("--state", required=True, choices=CODES, metavar="STATE", help="slug from states.json")
        s.add_argument("--work", default="work")
        if c == "clean":
            s.add_argument("--out", required=True)
    s = sub.add_parser("tiles")
    s.add_argument("--in", dest="src", required=True)
    s.add_argument("--out", required=True)
    a = ap.parse_args()
    if a.cmd == "fetch":
        fetch(CODES[a.state], a.work)
    elif a.cmd == "clean":
        cmd_clean(a)
    else:
        cmd_tiles(a)


if __name__ == "__main__":
    main()
