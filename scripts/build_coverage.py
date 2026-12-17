#!/usr/bin/env python3
"""Builds cell_coverage.bin, the cell phone coverage file in each state map pack.

Source: the FCC National Broadband Map (Broadband Data Collection), "Provider - Hexagon Coverage"
files for Mobile Broadband. Each carrier files where its 4G LTE and 5G service reaches, as H3
resolution 9 hexagons (about 0.1 km2 each), with an environment flag:
    environmnt 1 = reaches a phone inside a moving vehicle (and outdoors)
    environmnt 0 = outdoor stationary only (so in a moving truck it's weak or gone)
The FCC's public data API needs a free account: an FCC username and an API token ("hash value"),
made at https://broadbandmap.fcc.gov (Manage API Access). The workflow reads them from the repo
secrets FCC_USERNAME and FCC_API_TOKEN.

What the app gets per state: a grid over the state (about 200 m squares) where each square says,
for each carrier, 2 = good in a vehicle, 1 = outdoor only (weak in a vehicle), 0 = none reported.
Squares outside the state are marked "no data" (255) so the app asks the neighbouring state's file.

File format (gzip of big-endian data, read by the app's CoverageGrid.read):
    b"CELLCOV1"
    f64 south, f64 west, f64 lat_step, f64 lon_step, i32 rows, i32 cols
    u8 carrier count, then each carrier id as Java "modified UTF" (u16 length + bytes)
    as-of date (same UTF form)
    for each row, south to north: i32 run count, then runs of (i32 first column, u8 value)
    value: carrier k's code in bits 2k..2k+1 (0 none, 1 outdoor only, 2 in vehicle); 255 = not in this state

Usage:
    build_coverage.py list --out listing.json            (needs FCC_USERNAME, FCC_API_TOKEN)
    build_coverage.py state --listing listing.json --state virginia --poly virginia.poly --out virginia.bin
    build_coverage.py state --hexes att=a.csv,verizon=v.csv --as-of 2025-06-30 --state test --poly t.poly --out t.bin
                                                          (local test: hexagon files instead of the FCC)
Needs: pip install h3 numpy
"""
import argparse
import csv
import gzip
import io
import json
import math
import os
import sqlite3
import struct
import sys
import time
import urllib.request
import zipfile

import numpy as np
from h3.api import basic_int as h3

API = "https://broadbandmap.fcc.gov/api/public/map"

# Carriers the app offers, in file order (at most 4: two bits each in one byte).
# Names are matched against the FCC's provider_name, lower case.
CARRIERS = [
    ("att", ["at&t"]),
    ("verizon", ["verizon", "cellco"]),
    ("tmobile", ["t-mobile", "tmobile"]),
    ("uscellular", ["united states cellular", "uscellular", "us cellular"]),
]
OUTSIDE = 255
# Grid squares: about 220 m north-south; east-west widened by latitude so squares stay square.
LAT_STEP = 0.002
MAX_CELLS = 60_000_000  # big states (Alaska) get a coarser grid to keep the build quick

STATE_FIPS = {
    "alabama": "01", "alaska": "02", "arizona": "04", "arkansas": "05", "california": "06", "colorado": "08",
    "connecticut": "09", "delaware": "10", "district-of-columbia": "11", "florida": "12", "georgia": "13",
    "hawaii": "15", "idaho": "16", "illinois": "17", "indiana": "18", "iowa": "19", "kansas": "20",
    "kentucky": "21", "louisiana": "22", "maine": "23", "maryland": "24", "massachusetts": "25",
    "michigan": "26", "minnesota": "27", "mississippi": "28", "missouri": "29", "montana": "30",
    "nebraska": "31", "nevada": "32", "new-hampshire": "33", "new-jersey": "34", "new-mexico": "35",
    "new-york": "36", "north-carolina": "37", "north-dakota": "38", "ohio": "39", "oklahoma": "40",
    "oregon": "41", "pennsylvania": "42", "rhode-island": "44", "south-carolina": "45",
    "south-dakota": "46", "tennessee": "47", "texas": "48", "utah": "49", "vermont": "50",
    "virginia": "51", "washington": "53", "west-virginia": "54", "wisconsin": "55", "wyoming": "56",
}


# ---------------------------------------------------------------- FCC API

def api_get(path, binary=False, tries=6):
    req = urllib.request.Request(API + path, headers={
        "username": os.environ["FCC_USERNAME"],
        "hash_value": os.environ["FCC_API_TOKEN"],
        "User-Agent": "truck-alerts-maps (GitHub Actions)",
    })
    for i in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=600) as r:
                data = r.read()
                return data if binary else json.loads(data)
        except Exception as e:  # noqa: BLE001 - FCC drops connections now and then
            if i == tries - 1:
                raise
            print(f"  {path}: {e}; retrying", file=sys.stderr)
            time.sleep(30 * (i + 1))


def carrier_of(provider_name):
    n = (provider_name or "").lower()
    for cid, names in CARRIERS:
        if any(k in n for k in names):
            return cid
    return None


def wanted(row):
    """Provider hexagon coverage files for 4G LTE, and 5G at the 7/1 tier (35/3 lies inside it)."""
    tech = str(row.get("technology_code") or "")
    desc = str(row.get("technology_code_desc") or "").lower()
    tier = str(row.get("speed_tier") or "")
    is4g = tech == "400" or "4g" in desc or "lte" in desc
    is5g = tech == "500" or "5g" in desc
    return (is4g or (is5g and tier in ("", "7/1"))) and carrier_of(row.get("provider_name"))


def list_files(out):
    dates = api_get("/listAsOfDates")["data"]
    dates = sorted({d["as_of_date"][:10] for d in dates if str(d.get("data_type", "availability")).lower() == "availability"}, reverse=True)
    for as_of in dates:
        rows = api_get(f"/downloads/listAvailabilityData/{as_of}?category=Provider&subcategory=Hexagon%20Coverage"
                       f"&technology_type=Mobile%20Broadband").get("data") or []
        keep = [r for r in rows if wanted(r)]
        print(f"{as_of}: {len(rows)} mobile hexagon files, {len(keep)} for our carriers")
        if keep:
            print("example:", json.dumps(keep[0]))
            json.dump({"as_of": as_of, "files": keep}, open(out, "w"), indent=1)
            return
    sys.exit("No mobile hexagon coverage files found for any date")


# ---------------------------------------------------------------- reading hexagon files

def read_hexes(blob_or_path):
    """(h3 cell, environment) pairs from an FCC zip (GeoPackage, shapefile or CSV inside) or a CSV."""
    if isinstance(blob_or_path, str) and blob_or_path.endswith(".csv"):
        with open(blob_or_path, newline="") as f:
            yield from _from_rows(csv.DictReader(f))
        return
    data = open(blob_or_path, "rb").read() if isinstance(blob_or_path, str) else blob_or_path
    z = zipfile.ZipFile(io.BytesIO(data))
    names = z.namelist()
    gpkg = [n for n in names if n.lower().endswith(".gpkg")]
    dbf = [n for n in names if n.lower().endswith(".dbf")]
    csvs = [n for n in names if n.lower().endswith(".csv")]
    if gpkg:
        tmp = "/tmp/_cov.gpkg"
        with open(tmp, "wb") as f:
            f.write(z.read(gpkg[0]))
        db = sqlite3.connect(tmp)
        table = db.execute("select table_name from gpkg_contents where data_type = 'features' limit 1").fetchone()[0]
        cols = [r[1] for r in db.execute(f'pragma table_info("{table}")')]
        hcol = next(c for c in cols if c.lower() == "h3_res9_id")
        ecol = next((c for c in cols if c.lower().startswith("environ")), None)
        q = f'select "{hcol}", {f"{chr(34)}{ecol}{chr(34)}" if ecol else "1"} from "{table}"'
        for h, e in db.execute(q):
            yield _cell(h), _env(e)
        db.close()
        os.remove(tmp)
    elif dbf:
        yield from _from_rows(_dbf_rows(z.read(dbf[0])))
    elif csvs:
        yield from _from_rows(csv.DictReader(io.TextIOWrapper(z.open(csvs[0]), encoding="utf-8-sig")))
    else:
        raise ValueError(f"no .gpkg, .dbf or .csv in zip: {names}")


def _from_rows(rows):
    for r in rows:
        low = {k.lower(): v for k, v in r.items()}
        h = low.get("h3_res9_id")
        if h:
            yield _cell(h), _env(low.get("environmnt", low.get("environment", 1)))


def _cell(h):
    return int(h, 16) if isinstance(h, str) else int(h)


def _env(e):
    try:
        return 1 if int(float(e)) >= 1 else 0
    except (TypeError, ValueError):
        return 1


def _dbf_rows(data):
    """Minimal dBase III reader (shapefile attributes)."""
    n, hlen, rlen = struct.unpack("<xxxxIHH", data[:12])
    fields, pos = [], 32
    while data[pos] != 0x0D:
        name = data[pos:pos + 11].split(b"\0")[0].decode()
        fields.append((name, data[pos + 16]))
        pos += 32
    for i in range(n):
        rec = data[hlen + i * rlen: hlen + (i + 1) * rlen]
        if rec[:1] == b"*":
            continue
        out, off = {}, 1
        for name, size in fields:
            out[name] = rec[off:off + size].decode("latin-1").strip()
            off += size
        yield out


# ---------------------------------------------------------------- state outline

def read_poly(path):
    """Osmosis .poly file -> list of rings [(lon, lat), ...] (holes too; even-odd fill handles them)."""
    rings, ring = [], None
    with open(path) as f:
        lines = [l.strip() for l in f if l.strip()]
    for line in lines[1:]:
        if ring is None:
            if line == "END":
                break
            ring = []
        elif line == "END":
            rings.append(ring)
            ring = None
        else:
            lon, lat = line.split()[:2]
            ring.append((float(lon), float(lat)))
    return rings


def edges(rings):
    x1, y1, x2, y2 = [], [], [], []
    for r in rings:
        for i in range(len(r)):
            a, b = r[i - 1], r[i]
            if a[1] != b[1]:
                x1.append(a[0]); y1.append(a[1]); x2.append(b[0]); y2.append(b[1])
    return tuple(np.array(v) for v in (x1, y1, x2, y2))


def inside_spans(e, y):
    """Longitude spans of the state along latitude y (scanline, even-odd)."""
    x1, y1, x2, y2 = e
    m = (y1 > y) != (y2 > y)
    xs = np.sort(x1[m] + (y - y1[m]) * (x2[m] - x1[m]) / (y2[m] - y1[m]))
    return list(zip(xs[0::2], xs[1::2]))


# ---------------------------------------------------------------- grid

def build_grid(rings, codes):
    """codes: h3 cell -> combined byte. Returns (header tuple, rows of runs)."""
    lons = [p[0] for r in rings for p in r]
    lats = [p[1] for r in rings for p in r]
    west, east, south, north = min(lons), max(lons), min(lats), max(lats)
    lat_step = LAT_STEP
    lon_step = lat_step / max(0.2, math.cos(math.radians((south + north) / 2)))
    while (north - south) / lat_step * (east - west) / lon_step > MAX_CELLS:
        lat_step *= 1.25
        lon_step *= 1.25
    rows = int(math.ceil((north - south) / lat_step))
    cols = int(math.ceil((east - west) / lon_step))
    e = edges(rings)
    out = []
    covered = 0
    for r in range(rows):
        lat = south + (r + 0.5) * lat_step
        line = bytearray([OUTSIDE]) * cols
        for a, b in inside_spans(e, lat):
            c0 = max(0, int(math.ceil((a - west) / lon_step - 0.5)))
            c1 = min(cols - 1, int(math.floor((b - west) / lon_step - 0.5)))
            for c in range(c0, c1 + 1):
                v = codes.get(h3.latlng_to_cell(lat, west + (c + 0.5) * lon_step, 9), 0)
                line[c] = v
                covered += v != 0
        runs = []
        prev = None
        for c, v in enumerate(line):
            if v != prev:
                runs.append((c, v))
                prev = v
        out.append(runs)
    return (south, west, lat_step, lon_step, rows, cols), out, covered


def write_bin(path, header, rows, carrier_ids, as_of):
    def utf(s):
        b = s.encode()
        return struct.pack(">H", len(b)) + b
    buf = io.BytesIO()
    buf.write(b"CELLCOV1")
    buf.write(struct.pack(">ddddii", *header))
    buf.write(struct.pack(">B", len(carrier_ids)))
    for c in carrier_ids:
        buf.write(utf(c))
    buf.write(utf(as_of))
    for runs in rows:
        buf.write(struct.pack(">i", len(runs)))
        for c, v in runs:
            buf.write(struct.pack(">iB", c, v))
    with open(path, "wb") as f:
        f.write(gzip.compress(buf.getvalue(), 9, mtime=0))


def combine(per_carrier):
    """{carrier id: {cell: env}} -> {cell: byte}; carrier k in bits 2k..2k+1, 2 = in vehicle, 1 = outdoor."""
    order = [cid for cid, _ in CARRIERS]
    codes = {}
    for cid, cells in per_carrier.items():
        shift = 2 * order.index(cid)
        for cell, env in cells.items():
            codes[cell] = codes.get(cell, 0) | ((2 if env else 1) << shift)
    return codes


def build_state(args):
    per_carrier = {}
    as_of = args.as_of
    if args.hexes:
        for part in args.hexes.split(","):
            cid, path = part.split("=", 1)
            cells = per_carrier.setdefault(cid, {})
            for cell, env in read_hexes(path):
                cells[cell] = max(cells.get(cell, 0), env)
    else:
        listing = json.load(open(args.listing))
        as_of = listing["as_of"]
        fips = STATE_FIPS[args.state]
        files = [f for f in listing["files"] if str(f.get("state_fips", "")).zfill(2) == fips]
        if not files:
            print(f"{args.state}: no FCC mobile files")
        for f in files:
            cid = carrier_of(f.get("provider_name"))
            t = time.time()
            blob = api_get(f"/downloads/downloadFile/availability/{f['file_id']}", binary=True)
            cells = per_carrier.setdefault(cid, {})
            n = 0
            for cell, env in read_hexes(blob):
                if cell_res_ok(cell):
                    cells[cell] = max(cells.get(cell, 0), env)
                    n += 1
            print(f"  {f.get('file_name')}: {len(blob) / 1e6:.1f} MB, {n} hexagons ({time.time() - t:.0f} s)")
    if not per_carrier:
        sys.exit(f"{args.state}: no coverage data")
    for cid, cells in per_carrier.items():
        inv = sum(1 for v in cells.values() if v)
        print(f"  {cid}: {len(cells)} hexagons, {inv} in-vehicle")
    t = time.time()
    header, rows, covered = build_grid(read_poly(args.poly), combine(per_carrier))
    write_bin(args.out, header, rows, [cid for cid, _ in CARRIERS], as_of or "")
    print(f"{args.state}: grid {header[4]} x {header[5]}, {covered} squares with service, "
          f"{os.path.getsize(args.out) / 1e6:.2f} MB ({time.time() - t:.0f} s)")


def cell_res_ok(cell):
    return h3.get_resolution(cell) == 9


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("list")
    a.add_argument("--out", required=True)
    b = sub.add_parser("state")
    b.add_argument("--state", required=True)
    b.add_argument("--poly", required=True)
    b.add_argument("--out", required=True)
    b.add_argument("--listing")
    b.add_argument("--hexes", help="local test: carrier=file.csv,... with h3_res9_id and environmnt columns")
    b.add_argument("--as-of", default="")
    args = ap.parse_args()
    if args.cmd == "list":
        list_files(args.out)
    else:
        build_state(args)


if __name__ == "__main__":
    main()
