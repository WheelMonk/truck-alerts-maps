#!/usr/bin/env python3
"""Builds 5g_sites.json, the list of 5G cell sites in each state map pack.

The app uses it for mmWave tower alerts ("possible millimeter wave tower within 300 meters").
No public list says which towers carry mmWave (FR2) radios, so this ships every 5G (NR) site
OpenCelliD knows about; the app marks the ones the phone itself confirms as mmWave.

Source: OpenCelliD (https://opencellid.org), crowd-sourced cell positions, CC BY-SA 4.0.
Downloads need a free API token (env OPENCELLID_TOKEN). One gzip CSV per US mobile country code
(310-316) holds every cell; columns:
    radio,mcc,net,area,cell,unit,lon,lat,range,samples,changeable,created,updated,averageSignal
OpenCelliD's position for a cell is the average of where phones heard it, not the tower itself.

How cells become sites:
  1. Keep radio == NR, inside the US, updated in the last MAX_AGE_YEARS years.
  2. Per carrier (mcc+net), cells within SAME_SITE_M of each other are one site (a tower's sectors),
     placed at the samples-weighted average.
  3. Sites of different carriers within SHARED_TOWER_M are one tower (shared towers are common),
     listing every carrier on it.
  4. Towers that look like mmWave small cells get "m": 1 ("more likely"): every cell on them has a
     short OpenCelliD range (at most SHORT_RANGE_M, below OpenCelliD's 1,000 m default, from at
     least MIN_SITE_SAMPLES samples) and at least
     DENSE_NEIGHBOURS other 5G towers stand within DENSE_RADIUS_M (mmWave is built in dense
     downtowns, stadiums and the like). A guess from public data, not a confirmation.
  5. Each tower goes into the state whose outline holds it. Outlines come from the US Census
     cartographic boundary file (one small download for every state), or from <slug>.poly files in
     --polys when given. A tower just past a state line belongs to the neighbouring state; the app
     loads every installed state at once, so that's fine.

Usage:
  build_cell_sites.py --states virginia,maryland --out out/ [--work work/] [--polys dir/]
  build_cell_sites.py --states all --out out/
  build_cell_sites.py --csv 310.csv.gz,311.csv.gz ...    (local test: use these instead of downloading)
Writes out/<slug>.json for each state. Python standard library only.
"""
import argparse
import csv
import gzip
import struct
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
import zipfile


MCCS = ["310", "311", "312", "313", "314", "315", "316"]
REQUIRED_MCCS = {"310", "311"}
URLS = [
    "https://opencellid.org/ocid/downloads?token={t}&type=mcc&file={m}.csv.gz",
    "https://opencellid.org/downloads.php?token={t}&type=mcc&file={m}.csv.gz",
]
CENSUS_URLS = [
    "https://www2.census.gov/geo/tiger/GENZ2024/shp/cb_2024_us_state_5m.zip",
    "https://www2.census.gov/geo/tiger/GENZ2023/shp/cb_2023_us_state_5m.zip",
]
UA = "TruckAlertsMaps/1.0 (5G site builder; github.com/WheelMonk/truck-alerts-maps)"
SAME_SITE_M = 150.0
SHARED_TOWER_M = 50.0
MAX_AGE_YEARS = 3
# OpenCelliD's range for 5G cells sits at its 1,000 m default for most cells (p10-p50 = 1000 in the
# 2026-12-18 data; p5 = 880, p1 = 548), so "short" means measured below that, from enough samples.
SHORT_RANGE_M = 800
MIN_SITE_SAMPLES = 5
DENSE_RADIUS_M = 1000.0
DENSE_NEIGHBOURS = 3
US_BBOX = (-180.0, 17.5, -64.0, 72.0)  # lon/lat box around the 50 states + DC (+ Puerto Rico, dropped by outlines)

CARRIERS = {
    "AT&T": ["310410", "310280", "310150", "310170", "310380", "310560", "310680", "310980", "313100"],
    "T-Mobile": ["310260", "310160", "310200", "310210", "310220", "310230", "310240", "310250", "310270",
                 "310310", "310490", "310660", "310800", "311490", "311660", "311882", "312250"],
    "Verizon": ["311480", "311481", "311482", "311483", "311484", "311485", "311486", "311487", "311488",
                "311489", "310004", "310010", "310012", "310013", "311110", "311270", "311390"],
    "Dish": ["313340", "313350", "313360", "313370", "313380", "313390"],
    "UScellular": ["311580", "311588"],
}
CARRIER_OF = {plmn: name for name, plmns in CARRIERS.items() for plmn in plmns}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def plmn(mcc, net):
    return f"{int(mcc)}{int(net):03d}"


def download(mcc, token, work, tries=4):
    """One MCC's gzip CSV, cached in work/. Returns the path, or None when OpenCelliD has none."""
    path = os.path.join(work, f"ocid-{mcc}.csv.gz")
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return path
    last = None
    for url in URLS:
        for i in range(tries):
            try:
                req = urllib.request.Request(url.format(t=token, m=mcc), headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=600) as r:
                    data = r.read()
                if data[:2] != b"\x1f\x8b":
                    # OpenCelliD answers bad tokens, daily limits and missing files with a short text page.
                    msg = data[:200].decode("utf-8", "replace").strip()
                    if "not found" in msg.lower() or "no such file" in msg.lower():
                        return None
                    raise RuntimeError(f"not a gzip file: {msg!r}")
                with open(path + ".tmp", "wb") as f:
                    f.write(data)
                os.replace(path + ".tmp", path)
                log(f"MCC {mcc}: {len(data) / 1e6:.1f} MB")
                return path
            except urllib.error.HTTPError as e:
                last = e
                if e.code == 404:
                    break
            except Exception as e:  # noqa: BLE001 - network hiccups: retry
                last = e
            time.sleep(20 * (i + 1))
            if mcc not in REQUIRED_MCCS:
                break  # optional file: one try per address
    raise RuntimeError(f"MCC {mcc}: download failed: {last}")


def read_cells(paths, now=None):
    """NR cells from OpenCelliD CSVs -> list of dicts (plmn, cell, lat, lon, samples, range)."""
    now = now or time.time()
    oldest = now - MAX_AGE_YEARS * 365.25 * 86400
    out = []
    for p in paths:
        opener = gzip.open if p.endswith(".gz") else open
        with opener(p, "rt", newline="") as f:
            for row in csv.reader(f):
                if len(row) < 13 or row[0] != "NR":  # also skips a header row
                    continue
                try:
                    lon, lat = float(row[6]), float(row[7])
                    updated = int(row[12] or 0)
                    samples = max(1, int(row[9] or 1))
                    rng = int(float(row[8] or 0))
                    cell = int(row[4])
                except ValueError:
                    continue
                if updated and updated < oldest:
                    continue
                if not (US_BBOX[0] <= lon <= US_BBOX[2] and US_BBOX[1] <= lat <= US_BBOX[3]):
                    continue
                out.append({"plmn": plmn(row[1], row[2]), "cell": cell, "lat": lat, "lon": lon, "samples": samples, "range": rng})
    return out


def dist_m(a_lat, a_lon, b_lat, b_lon):
    k = math.pi / 180
    x = (b_lon - a_lon) * k * math.cos((a_lat + b_lat) / 2 * k)
    y = (b_lat - a_lat) * k
    return 6371000.0 * math.hypot(x, y)


def cluster(points, radius_m, key=None):
    """Greedy: biggest point first takes every unclaimed point within radius_m (same key). Grid-indexed."""
    cell_deg = radius_m / 111000.0 * 2
    grid = {}
    for i, p in enumerate(points):
        grid.setdefault((int(p["lat"] // cell_deg), int(p["lon"] // cell_deg)), []).append(i)
    used = [False] * len(points)
    groups = []
    for i in sorted(range(len(points)), key=lambda i: -points[i]["samples"]):
        if used[i]:
            continue
        p = points[i]
        gy, gx = int(p["lat"] // cell_deg), int(p["lon"] // cell_deg)
        group = []
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                for j in grid.get((gy + dy, gx + dx), ()):
                    q = points[j]
                    if used[j] or (key and key(q) != key(p)):
                        continue
                    if dist_m(p["lat"], p["lon"], q["lat"], q["lon"]) <= radius_m:
                        used[j] = True
                        group.append(q)
        groups.append(group)
    return groups


def sites(cells):
    """Cells -> towers: [{id, lat, lon, c (carriers), n (cells)}]."""
    per_carrier = []
    for g in cluster(cells, SAME_SITE_M, key=lambda c: c["plmn"]):
        w = sum(c["samples"] for c in g)
        per_carrier.append({
            "lat": sum(c["lat"] * c["samples"] for c in g) / w,
            "lon": sum(c["lon"] * c["samples"] for c in g) / w,
            "samples": w,
            "plmn": g[0]["plmn"],
            "first": min(c["cell"] for c in g),
            "cells": len(g),
            # 0 = OpenCelliD has no range estimate for any of them.
            "max_range": max(c.get("range", 0) for c in g),
        })
    towers = []
    for g in cluster(per_carrier, SHARED_TOWER_M):
        head = g[0]
        names = sorted({CARRIER_OF.get(s["plmn"], "") for s in g} - {""})
        towers.append({
            # Stable from month to month as long as the tower's lowest cell id stays the same.
            "id": f"o{head['plmn']}-{head['first']}",
            "lat": round(head["lat"], 5),
            "lon": round(head["lon"], 5),
            "c": ", ".join(names),
            "n": sum(s["cells"] for s in g),
            "_range": max(s["max_range"] for s in g),
            "_samples": sum(s["samples"] for s in g),
        })
    try_thresholds(towers)
    mark_likely(towers)
    for t in towers:
        t.pop("_range"); t.pop("_samples")
    towers.sort(key=lambda t: (t["lat"], t["lon"]))
    return towers


def mark_likely(towers, short_range_m=None):
    """Sets "m": 1 on short-range towers with enough 5G neighbours (see step 4 above)."""
    short_range_m = short_range_m or SHORT_RANGE_M
    cell_deg = DENSE_RADIUS_M / 111000.0
    grid = {}
    for i, t in enumerate(towers):
        grid.setdefault((int(t["lat"] // cell_deg), int(t["lon"] // cell_deg)), []).append(i)
    for i, t in enumerate(towers):
        short = 0 < t["_range"] <= short_range_m and t["_samples"] >= MIN_SITE_SAMPLES
        if not short:
            continue
        gy, gx = int(t["lat"] // cell_deg), int(t["lon"] // cell_deg)
        near = 0
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                for j in grid.get((gy + dy, gx + dx), ()):
                    if j != i and dist_m(t["lat"], t["lon"], towers[j]["lat"], towers[j]["lon"]) <= DENSE_RADIUS_M:
                        near += 1
        if near >= DENSE_NEIGHBOURS:
            t["m"] = 1


def try_thresholds(towers):
    """Logs how many towers each short-range threshold would flag, for tuning."""
    out = []
    for r in (500, 600, 700, 800, 900, 999):
        trial = [dict(t) for t in towers]
        mark_likely(trial, r)
        out.append(f"{r} m: {sum(1 for t in trial if t.get('m')):,}")
    log("flagged at short-range thresholds: " + ", ".join(out))


def read_poly(path):
    """Osmosis .poly file -> list of rings [(lon, lat), ...] (same reader as build_coverage.py)."""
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


def fetch(urls, path, tries=4):
    """First of urls that downloads, saved to path (cached)."""
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return path
    last = None
    for url in urls:
        for i in range(tries):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=300) as r:
                    data = r.read()
                with open(path + ".tmp", "wb") as f:
                    f.write(data)
                os.replace(path + ".tmp", path)
                return path
            except urllib.error.HTTPError as e:
                last = e
                if e.code == 404:
                    break
            except Exception as e:  # noqa: BLE001 - network hiccups: retry
                last = e
            time.sleep(15 * (i + 1))
    raise RuntimeError(f"download failed: {last}")


def read_dbf(data):
    """dBase table -> list of {field: text}."""
    n, hlen, rlen = struct.unpack("<xxxxIHH", data[:12])
    fields, off = [], 32
    while data[off] != 0x0D:
        name = data[off:off + 11].split(b"\0")[0].decode("latin-1")
        fields.append((name, data[off + 16]))
        off += 32
    rows = []
    for r in range(n):
        rec = data[hlen + r * rlen: hlen + (r + 1) * rlen]
        pos, row = 1, {}
        for name, size in fields:
            row[name] = rec[pos:pos + size].decode("latin-1").strip()
            pos += size
        rows.append(row)
    return rows


def read_shp_polygons(data):
    """Shapefile polygons -> list (one per record) of rings [(lon, lat), ...]."""
    out, off = [], 100
    while off + 8 <= len(data):
        _, words = struct.unpack(">ii", data[off:off + 8])
        body = data[off + 8: off + 8 + words * 2]
        off += 8 + words * 2
        rings = []
        if struct.unpack("<i", body[:4])[0] in (5, 15, 25):
            nparts, npoints = struct.unpack("<ii", body[36:44])
            parts = list(struct.unpack(f"<{nparts}i", body[44:44 + 4 * nparts])) + [npoints]
            base = 44 + 4 * nparts
            pts = struct.unpack(f"<{2 * npoints}d", body[base:base + 16 * npoints])
            for a, b in zip(parts, parts[1:]):
                rings.append([(pts[2 * k], pts[2 * k + 1]) for k in range(a, b)])
        out.append(rings)
    return out


def census_outlines(work):
    """State name -> rings, from the Census cartographic boundary shapefile."""
    z = zipfile.ZipFile(fetch(CENSUS_URLS, os.path.join(work, "census-states.zip")))
    shp = next(n for n in z.namelist() if n.endswith(".shp"))
    dbf = next(n for n in z.namelist() if n.endswith(".dbf"))
    names = [r.get("NAME", "") for r in read_dbf(z.read(dbf))]
    return dict(zip(names, read_shp_polygons(z.read(shp))))


def inside(rings, lon, lat):
    """Even-odd point-in-polygon over every ring (holes included)."""
    hit = False
    for ring in rings:
        n = len(ring)
        for i in range(n):
            x1, y1 = ring[i]
            x2, y2 = ring[(i + 1) % n]
            if (y1 > lat) != (y2 > lat) and lon < (x2 - x1) * (lat - y1) / (y2 - y1) + x1:
                hit = not hit
    return hit


def bbox(rings):
    xs = [x for r in rings for x, _ in r]
    ys = [y for r in rings for _, y in r]
    return min(xs), min(ys), max(xs), max(ys)


def document(towers):
    # No build time here, so a month with no changes gives the same file (and no upload).
    return {
        "format": 1,
        "source": "OpenCelliD (opencellid.org), CC BY-SA 4.0",
        "note": "5G (NR) sites; positions are averaged from where phones heard each cell. Not every site has mmWave; m=1 marks short-range sites in dense areas (more likely mmWave).",
        "sites": towers,
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--states", default="all")
    ap.add_argument("--states-file", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "states.json"))
    ap.add_argument("--polys", help="folder holding <slug>.poly outlines (default: US Census state outlines)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--work", default="work")
    ap.add_argument("--csv", help="comma-separated local OpenCelliD CSV(.gz) files instead of downloading")
    a = ap.parse_args()

    states = json.load(open(a.states_file))["states"]
    if a.states != "all":
        want = {s.strip() for s in a.states.split(",") if s.strip()}
        states = [s for s in states if s["slug"] in want]
        missing = want - {s["slug"] for s in states}
        if missing:
            sys.exit(f"Unknown states: {', '.join(sorted(missing))}")
    os.makedirs(a.out, exist_ok=True)
    os.makedirs(a.work, exist_ok=True)

    if a.csv:
        paths = a.csv.split(",")
    else:
        token = os.environ.get("OPENCELLID_TOKEN", "").strip()
        if not token:
            sys.exit("OPENCELLID_TOKEN is not set (free token from opencellid.org; save it as a repository secret)")
        paths = []
        for m in MCCS:
            try:
                p = download(m, token, a.work)
            except RuntimeError as e:
                # 310 and 311 hold nearly every US cell; the small ones are optional (316 has no file).
                if m in REQUIRED_MCCS:
                    raise
                log(f"skipped: {e}")
                continue
            if p:
                paths.append(p)
    cells = read_cells(paths)
    log(f"{len(cells):,} 5G cells")
    rs = sorted(c["range"] for c in cells if c["range"] > 0)
    if rs:
        pct = {q: rs[min(len(rs) - 1, int(len(rs) * q / 100))] for q in (1, 5, 10, 25, 50, 75, 90)}
        log(f"cell range (m): {len(cells) - len(rs):,} unknown; percentiles " + ", ".join(f"p{q}={v}" for q, v in pct.items()))
        samp = sorted(c["samples"] for c in cells)
        log(f"samples per cell: p10={samp[len(samp) // 10]}, p50={samp[len(samp) // 2]}, p90={samp[len(samp) * 9 // 10]}")
    towers = sites(cells)
    log(f"{len(towers):,} 5G towers, {sum(1 for t in towers if t.get('m')):,} more likely mmWave")

    census = None if a.polys else census_outlines(a.work)
    for s in states:
        if census is not None:
            rings = census.get(s["name"])
        else:
            poly = os.path.join(a.polys, f"{s['slug']}.poly")
            rings = read_poly(poly) if os.path.exists(poly) else None
        if not rings:
            log(f"{s['slug']}: no outline, skipped")
            continue
        x0, y0, x1, y1 = bbox(rings)
        mine = [t for t in towers if x0 <= t["lon"] <= x1 and y0 <= t["lat"] <= y1 and inside(rings, t["lon"], t["lat"])]
        with open(os.path.join(a.out, f"{s['slug']}.json"), "w") as f:
            json.dump(document(mine), f, separators=(",", ":"))
        log(f"{s['slug']}: {len(mine):,} towers ({sum(1 for t in mine if t.get('m')):,} more likely mmWave)")


if __name__ == "__main__":
    main()
