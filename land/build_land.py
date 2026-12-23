#!/usr/bin/env python3
"""Whose land is it: public_land.pmtiles for one state, for the app's land layer and "whose land am I on?".

Source: USGS PAD-US 4.1 (Protected Areas Database of the United States, public domain,
https://doi.org/10.5066/P96WBCHS), one file geodatabase per state from ScienceBase. Its combined layer holds land
that agencies own ("fee"), military and tribal land, special areas inside them (wilderness, monuments) and
conservation easements on private land. The outer "proclamation" boundaries of forests and parks aren't in that
layer, and aren't wanted: they take in a lot of private land.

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
Needs GDAL (ogr2ogr), tippecanoe and Python's shapely. Test: python3 scripts/test_build_land.py
"""
import argparse
import collections
import glob
import json
import math
import os
import random
import re
import subprocess
import sys
import time
import zipfile

ITEM = "https://www.sciencebase.gov/catalog/file/get/6759abcfd34edfeb8710a004"
FILE = "PADUS4_1_State_{}_GDB_KMZ.zip"
FIELDS = ["Category", "Own_Type", "Own_Name", "Loc_Own", "Mang_Type", "Mang_Name", "Loc_Mang", "Des_Tp", "Unit_Nm",
          "Loc_Nm", "Pub_Access", "GIS_Acres"]
ZOOM = 12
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
        if 4 < len(s) <= 60 and not re.search(r"(?i)unknown|_|\bland$|^(city|county|state|local|private|federal|joint|regional)\b(?! of)", s):
            return s
    return ""


def props(p):
    """The tile properties for one PAD-US record, or None to leave it out."""
    cat, d, own = text(p.get("Category")), text(p.get("Des_Tp")).upper(), text(p.get("Own_Type")).upper()
    if d in ("PROC", "OCS", "MPA") or cat == "Marine":
        return None
    name = text(p.get("Unit_Nm")) or text(p.get("Loc_Nm"))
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
    if name and d not in FARMS and len(name) > 2:
        out["n"] = tidy(name)
    return out


def tidy(name):
    """PAD-US has some names in capitals or as codes."""
    if name.isupper() and len(name) > 5:
        name = name.title()
    return name[:90]


# ---------------------------------------------------------------- steps

def fetch(state, work):
    os.makedirs(work, exist_ok=True)
    path = os.path.join(work, f"{state}.zip")
    url = f"{ITEM}?name={FILE.format(state)}"
    # ScienceBase answers 404 for files it has while its storage is out of reach, sometimes for many minutes.
    waits = [30, 60, 120, 300, 600, 900, 1200]
    for i in range(len(waits) + 1):
        try:
            subprocess.run(["curl", "-sSfL", "--connect-timeout", "30", "--max-time", "1500", "-o", path, url], check=True)
            with zipfile.ZipFile(path) as z:  # a web page instead of the file fails here
                names = [n for n in z.namelist() if ".gdb/" in n]
                if not names:
                    raise RuntimeError("no geodatabase in the zip")
                root = os.path.realpath(work)
                for n in names:
                    if not os.path.realpath(os.path.join(work, n)).startswith(root + os.sep):
                        raise RuntimeError(f"bad path in the zip: {n}")
                    z.extract(n, work)
            os.remove(path)
            log(f"{state}: geodatabase ready")
            return
        except Exception as e:  # noqa: BLE001 - any failure is worth another try
            if i == len(waits):
                raise
            log(f"trying again in {waits[i]} s: {e}")
            time.sleep(waits[i])


def read_state(state, work):
    gdb = glob.glob(os.path.join(work, f"*State{state}.gdb"))[0]
    layers = subprocess.run(["ogrinfo", "-q", gdb], capture_output=True, text=True, check=True).stdout
    layer = re.search(r"\b(PADUS\w*Comb\w*)", layers).group(1)
    raw = os.path.join(work, f"{state}-raw.geojsonseq")
    subprocess.run(["ogr2ogr", "-f", "GeoJSONSeq", raw, gdb, layer, "-t_srs", "EPSG:4326", "-select", ",".join(FIELDS),
                    "-nlt", "MULTIPOLYGON", "-lco", "COORDINATE_PRECISION=6", "--config", "OGR_ORGANIZE_POLYGONS", "ONLY_CCW"], check=True)
    want = int(re.search(r"Feature Count: (\d+)", subprocess.run(["ogrinfo", "-so", gdb, layer], capture_output=True, text=True, check=True).stdout).group(1))
    feats = []
    with open(raw, encoding="utf-8") as f:
        for line in f:
            line = line.strip("\x1e\n ")
            if line:
                feats.append(json.loads(line))
    if not feats or len(feats) != want:
        raise RuntimeError(f"{state}: read {len(feats)} of {want} shapes")
    return feats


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
    from shapely import make_valid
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
            g = make_valid(g)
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
