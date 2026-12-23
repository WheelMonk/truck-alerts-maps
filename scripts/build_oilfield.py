#!/usr/bin/env python3
"""Where the air may be worse because of oil and gas sites, one small file per state.

Reads OGIM, the Environmental Defense Fund's Oil and Gas Infrastructure Mapping database
(CC BY 4.0, https://doi.org/10.5281/zenodo.7466757), and marks squares of 1/200 degree
(about 0.35 x 0.3 miles) by what's nearby:

  wells    wells within 1.25 miles that together produce 100+ barrels a day (6,000 cubic feet of gas counts
           as a barrel). A Stanford study of 314 EPA monitors in California found more pollution within
           2 km of producing wells (https://purl.stanford.edu/ck681vy6518), with particles rising at 100 barrels
           a day. Without the production rule, old wells making a barrel or two a day would triple the area.
  flares   gas flares within 3 miles that burned 10+ million cubic feet in the newest year. Studies of flaring
           and births in South Texas count flares within 5 km (https://pubmed.ncbi.nlm.nih.gov/32673511/).
           The 10 million is our own cutoff, to leave out flares that hardly burn.
  plants   gas processing plants within 1.25 miles; our own choice, the same distance as wells.

OGIM has no wells for Virginia, Illinois and Indiana. Those come from the federal HIFLD list of oil and gas wells
(a US government work; the copy at https://doi.org/10.5281/zenodo.19950369 is CC BY 4.0), as the states had them in
2014 to 2016. Nobody publishes what each of those wells makes, so the state's total from the Energy Information
Administration is spread evenly over its wells.

Compressor stations are left out: most are along pipelines far from any oilfield. This is an estimate from
where the sites are. It says nothing about the air on a given day.

Output: oilfield-air-<state>.txt.gz (gzipped text) for every state, plus oilfield-air-index.json.
  oilfield-air 1 <squares per degree> <OGIM date>
  <row> <gap>,<length>,<kinds> <gap>,<length>,<kinds> ...
  end
A row counts squares north from the south pole, columns count east from -180. Each run starts
<gap> squares after the end of the one before. kinds adds up 1 (wells), 2 (flares), 4 (gas plants).

Needs numpy and pyogrio.
"""
import argparse
import gzip
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import zipfile

import numpy as np

import build_cell_sites as census

CONCEPT = "7466757"  # Zenodo's id for every version of OGIM; "latest" of it is the newest one
PER_DEG = 200
COLS = 360 * PER_DEG
MI_PER_DEG = 69.0
US = "UNITED STATES OF AMERICA"
WELLS, FLARES, PLANTS = 1, 2, 4

WELL_MI, WELL_BOE_DAY = 1.25, 100
# For a producing well in a state whose production isn't in OGIM: about what a middling US well makes, so
# it takes ten of them to count.
ASSUMED_BOE_DAY = 10
FLARE_MI, FLARE_MMCF_YEAR = 3, 10
PLANT_MI = 1.25

HIFLD_URL = "https://zenodo.org/records/19950369/files/Oil_and_Natural_Gas_Wells.gdb.zip?download=1"
HIFLD_MD5 = "46cc7c3de054fa83b14062a9fc85c0d6"
# State totals of 2024 in barrels and million cubic feet, from the EIA's "Field Production of Crude Oil" and "Natural
# Gas Gross Withdrawals" (https://www.eia.gov/dnav/). Virginia's oil is under 1,000 barrels a year.
EIA_YEAR = 2024
EIA_TOTALS = {"VA": (0, 80_887), "IL": (6_972_000, 3_191), "IN": (1_628_000, 3_251)}
STATE_NAMES = {"VA": "VIRGINIA", "IL": "ILLINOIS", "IN": "INDIANA"}  # as OGIM writes them
OIL_KINDS = {"OIL", "GAS AND OIL", "GAS OR OIL"}
GAS_KINDS = {"GAS", "DRY GAS", "COAL BED METHANE GAS"}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def covered(lat, lon, radius_mi, weight=None, at_least=1):
    """Squares where the points within [radius_mi] of the middle weigh [at_least] together (each weighs 1
    unless [weight] is given), as sorted (start, end) runs of flat square numbers (row * COLS + column,
    end not included)."""
    lat, lon = np.asarray(lat, float), np.asarray(lon, float)
    weight = np.ones(len(lat)) if weight is None else np.asarray(weight, float)
    first = np.ceil((lat - radius_mi / MI_PER_DEG + 90) * PER_DEG - 0.5).astype(np.int64)
    starts, ends, weights = [], [], []
    for k in range(int(2 * radius_mi / MI_PER_DEG * PER_DEG) + 2):
        row = first + k
        north = ((row + 0.5) / PER_DEG - 90 - lat) * MI_PER_DEG
        ok = np.abs(north) <= radius_mi
        half = np.sqrt(radius_mi ** 2 - north[ok] ** 2) / (MI_PER_DEG * np.cos(np.radians(lat[ok])))
        c0 = np.ceil((lon[ok] - half + 180) * PER_DEG - 0.5).astype(np.int64).clip(0, COLS)
        c1 = np.floor((lon[ok] + half + 180) * PER_DEG - 0.5).astype(np.int64).clip(-1, COLS - 1) + 1
        some = c1 > c0
        starts.append(row[ok][some] * COLS + c0[some])
        ends.append(row[ok][some] * COLS + c1[some])
        weights.append(weight[ok][some])
    return runs(np.concatenate(starts), np.concatenate(ends), np.concatenate(weights), at_least)


def runs(starts, ends, weight=None, at_least=1):
    """Where the intervals weigh [at_least] together, as sorted disjoint (start, end) arrays."""
    weight = np.ones(len(starts)) if weight is None else weight
    at, where = np.unique(np.concatenate([starts, ends]), return_inverse=True)
    step = np.bincount(where, np.concatenate([weight, -weight]), len(at))
    # A hair under the limit, because adding and taking away many decimals leaves tiny errors.
    on = np.concatenate([[False], np.cumsum(step) >= at_least - 1e-4, [False]])
    edge = np.flatnonzero(on[1:] != on[:-1])
    return at[edge[::2]], at[edge[1::2]]


def inside(cover, x):
    i = np.searchsorted(cover[0], x, side="right") - 1
    return (i >= 0) & (x < np.append(cover[1], 0)[i])


def state_cover(rings):
    """Squares whose middle is inside a state's outline ((lon, lat) rings, even-odd)."""
    starts, ends = [], []
    a = np.concatenate([np.asarray(r, float)[:-1] for r in rings])
    b = np.concatenate([np.asarray(r, float)[1:] for r in rings])
    lo, hi = np.minimum(a[:, 1], b[:, 1]), np.maximum(a[:, 1], b[:, 1])
    for row in range(int((lo.min() + 90) * PER_DEG), int((hi.max() + 90) * PER_DEG) + 1):
        y = (row + 0.5) / PER_DEG - 90
        m = (lo <= y) & (hi > y)
        x = np.sort(a[m, 0] + (y - a[m, 1]) / (b[m, 1] - a[m, 1]) * (b[m, 0] - a[m, 0]))
        c = np.ceil((x + 180) * PER_DEG - 0.5).astype(np.int64).clip(0, COLS)
        starts.append(row * COLS + c[::2])
        ends.append(row * COLS + c[1::2])
    s, e = np.concatenate(starts), np.concatenate(ends)
    return runs(s[e > s], e[e > s])


def combine(zones, clip):
    """(start, end, kinds) runs of the {kind: runs} zones inside [clip]."""
    row_edges = np.arange(clip[0][0] // COLS, clip[1][-1] // COLS + 2) * COLS
    at = np.unique(np.concatenate([row_edges, *clip, *(x for z in zones.values() for x in z)]))
    kinds = sum(k * inside(z, at) for k, z in zones.items()) * inside(clip, at)
    # Join neighbors of the same kind, but never across the end of a row.
    new = np.concatenate([[True], (kinds[1:] != kinds[:-1]) | (at[1:] % COLS == 0)])
    s, k = at[new], kinds[new]
    e = np.append(s[1:], at[-1])
    return s[k > 0], e[k > 0], k[k > 0]


def text(s, e, k, date):
    out = [f"oilfield-air 1 {PER_DEG} {date}"]
    row, end, parts = None, 0, []
    for a, b, kind in zip(s.tolist(), e.tolist(), k.tolist()):
        if a // COLS != row:
            if parts:
                out.append(" ".join(parts))
            row, end = a // COLS, a // COLS * COLS
            parts = [str(row)]
        parts.append(f"{a - end},{b - a},{kind}")
        end = b
    if parts:
        out.append(" ".join(parts))
    return "\n".join(out + ["end", ""])


def read_ogim(path):
    """US points on land: wells (lat, lon, barrels a day), flares and plants (lat, lon), and how much came
    from which state."""
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    us = f"COUNTRY = '{US}' AND ON_OFFSHORE = 'ONSHORE' AND LATITUDE IS NOT NULL AND LONGITUDE IS NOT NULL"

    def points(sql):
        return np.array(db.execute(sql).fetchall(), float).reshape(-1, 3)

    # Missing amounts are -999. Yearly totals.
    wells = points(f"""
        SELECT LATITUDE, LONGITUDE, (MAX(IFNULL(OIL_BBL, 0), 0) + MAX(IFNULL(CONDENSATE_BBL, 0), 0)
               + MAX(IFNULL(GAS_MCF, 0), 0) / 6) / 365.0 AS boe
        FROM Oil_and_Natural_Gas_Production
        WHERE {us} AND boe > 0 AND (STATE_PROV, PROD_YEAR) IN
              (SELECT STATE_PROV, MAX(PROD_YEAR) FROM Oil_and_Natural_Gas_Production WHERE COUNTRY = '{US}' GROUP BY 1)""")
    measured = {r[0]: r[1] for r in db.execute(
        f"SELECT STATE_PROV, MAX(PROD_YEAR) FROM Oil_and_Natural_Gas_Production WHERE {us} GROUP BY 1")}
    marks = ",".join("?" * len(measured))
    rest = f"FROM Oil_and_Natural_Gas_Wells WHERE {us} AND OGIM_STATUS = 'PRODUCING' AND STATE_PROV NOT IN ({marks})"
    counted = dict(db.execute(f"SELECT STATE_PROV, COUNT(*) {rest} GROUP BY 1", list(measured)))
    more = np.array(db.execute(f"SELECT LATITUDE, LONGITUDE, {ASSUMED_BOE_DAY} {rest}", list(measured)).fetchall(), float).reshape(-1, 3)
    year = max(r[1] for r in db.execute("PRAGMA table_info(Natural_Gas_Flaring_Detections)") if r[1].startswith("MMCF_"))
    flares = points(f"SELECT LATITUDE, LONGITUDE, {year} FROM Natural_Gas_Flaring_Detections WHERE {us} AND {year} >= {FLARE_MMCF_YEAR}")
    plants = points(f"SELECT LATITUDE, LONGITUDE, 1 FROM Gathering_and_Processing WHERE {us} AND OGIM_STATUS NOT IN ('ABANDONED', 'INACTIVE')")
    about = {"production_year": measured, "producing_wells_counted_as_10_barrels": counted, "flare_year": int(year[5:]),
             "wells": len(wells) + len(more), "flares": len(flares), "plants": len(plants)}
    return np.concatenate([wells, more]), flares, plants, about


def read_hifld(path):
    """Wells (lat, lon, state, status, kind) of the states in EIA_TOTALS, from the HIFLD geodatabase."""
    import pyogrio  # here, so the checks run without it

    states = ", ".join(f"'{st}'" for st in EIA_TOTALS)
    meta, _, _, cols = pyogrio.raw.read(path, columns=["LATITUDE", "LONGITUDE", "STATE", "STATUS", "PRODTYPE"],
                                        where=f"STATE IN ({states})", read_geometry=False)
    c = dict(zip(meta["fields"], cols))
    return [c[k] for k in ("LATITUDE", "LONGITUDE", "STATE", "STATUS", "PRODTYPE")]


def spread(lat, lon, state, status, kind):
    """Producing wells (lat, lon, barrels a day), each with an even share of its state's oil or gas, and how many
    of them each state has."""
    out, counted = [], {}
    for st, (oil_bbl, gas_mmcf) in EIA_TOTALS.items():
        mine = state == st
        # Virginia's all say "non-active" and "unknown", but there are 8,342 of them and the EIA counted 8,116
        # producing ones in 2024, nearly all gas: they're its producing gas wells with the wrong label.
        gas = mine if st == "VA" else mine & (status == "PRODUCING WELL") & np.isin(kind, list(GAS_KINDS))
        oil = mine & (status == "PRODUCING WELL") & np.isin(kind, list(OIL_KINDS))
        if st == "VA":
            oil = np.zeros_like(mine)
        for which, boe_day in ((oil, oil_bbl / 365), (gas, gas_mmcf * 1000 / 6 / 365)):
            if which.any():
                out.append(np.column_stack([lat[which], lon[which], np.full(which.sum(), boe_day / which.sum())]).astype(float))
        counted[STATE_NAMES[st]] = int(oil.sum() + gas.sum())
    return np.concatenate(out), counted


def newest():
    """(url, md5, date, size) of the newest OGIM GeoPackage."""
    out = subprocess.run(["curl", "-fsSL", "--retry", "5", "--retry-all-errors", "--max-time", "120",
                          f"https://zenodo.org/api/records/{CONCEPT}/versions/latest"], check=True, capture_output=True).stdout
    rec = json.loads(out)
    f = next(f for f in rec["files"] if f["key"].endswith(".gpkg"))
    return f"https://zenodo.org/records/{rec['id']}/files/{f['key']}?download=1", f["checksum"].removeprefix("md5:"), \
        rec["metadata"]["publication_date"], f["size"]


def download_hifld(work):
    """Folder of the HIFLD geodatabase."""
    path, folder = os.path.join(work, "hifld.zip"), os.path.join(work, "hifld")
    subprocess.run(["curl", "-fsSL", "--retry", "5", "--retry-all-errors", "--max-time", "600", "-o", path, HIFLD_URL], check=True)
    with open(path, "rb") as f:
        if hashlib.file_digest(f, "md5").hexdigest() != HIFLD_MD5:
            sys.exit("The HIFLD download doesn't match its checksum")
    with zipfile.ZipFile(path) as z:
        z.extractall(folder)
        table = next(n for n in z.namelist() if n.endswith(".gdbtable"))
    return os.path.join(folder, os.path.dirname(table))


def download(url, md5, size, path, parts=6):
    """Zenodo sends about 1 MB a second per connection, so a few ranges at once keep this under 10 minutes."""
    step = size // parts + 1
    names = [f"{path}.{i}" for i in range(parts)]
    jobs = [subprocess.Popen(["curl", "-fsSL", "--retry", "5", "--retry-all-errors", "-r", f"{i * step}-{min((i + 1) * step, size) - 1}",
                              "-o", n, url]) for i, n in enumerate(names)]
    if any([j.wait() for j in jobs]):
        sys.exit("Couldn't download OGIM")
    digest = hashlib.md5()
    with open(path + ".tmp", "wb") as out:
        for n in names:
            with open(n, "rb") as f:
                while block := f.read(1 << 22):
                    digest.update(block)
                    out.write(block)
            os.remove(n)
    if digest.hexdigest() != md5:
        sys.exit("The OGIM download doesn't match its checksum")
    os.replace(path + ".tmp", path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--work", default="work")
    ap.add_argument("--gpkg", help="an OGIM GeoPackage already on disk (needs --date)")
    ap.add_argument("--hifld", help="folder of the unpacked HIFLD geodatabase, if already on disk")
    ap.add_argument("--date", help="publication date of --gpkg")
    a = ap.parse_args()
    if a.gpkg and not a.date:
        ap.error("--gpkg needs --date")
    os.makedirs(a.out, exist_ok=True)
    os.makedirs(a.work, exist_ok=True)
    path, date = a.gpkg, a.date
    if not path:
        url, md5, date, size = newest()
        path = os.path.join(a.work, "ogim.gpkg")
        log(f"Downloading OGIM of {date}, {size >> 20} MB")
        download(url, md5, size, path)

    wells, flares, plants, about = read_ogim(path)
    log(json.dumps(about))
    # A renamed column or status would quietly empty the map; the 2026 file has 680,000, 2,500 and 478.
    if len(wells) < 400_000 or len(flares) < 800 or len(plants) < 200:
        sys.exit("Far fewer sites than expected: did OGIM change its tables?")

    more, counted = spread(*read_hifld(a.hifld or download_hifld(a.work)))
    # Once OGIM has a state's wells, counting them here too would double them.
    both = set(counted) & (set(about["production_year"]) | set(about["producing_wells_counted_as_10_barrels"]))
    if both:
        sys.exit(f"OGIM now has wells for {', '.join(sorted(both))}: take them out of EIA_TOTALS")
    if min(counted.values()) < 4_000:
        sys.exit(f"Far fewer wells than expected from HIFLD: {counted}")
    wells = np.concatenate([wells, more])
    about.update(wells=len(wells), state_total_spread_over_wells={"year": EIA_YEAR, **counted})
    log(json.dumps(about["state_total_spread_over_wells"]))
    zones = {
        WELLS: covered(wells[:, 0], wells[:, 1], WELL_MI, wells[:, 2], WELL_BOE_DAY),
        FLARES: covered(flares[:, 0], flares[:, 1], FLARE_MI),
        PLANTS: covered(plants[:, 0], plants[:, 1], PLANT_MI),
    }

    here = os.path.dirname(os.path.abspath(__file__))
    outlines = census.census_outlines(a.work)
    index = {"format": 1, "ogim_date": date, **about, "states": {}}
    for st in json.load(open(os.path.join(here, "..", "states.json")))["states"]:
        s, e, k = combine(zones, state_cover(outlines[st["name"]]))
        data = gzip.compress(text(s, e, k, date).encode(), 9, mtime=0)
        with open(os.path.join(a.out, f"oilfield-air-{st['slug']}.txt.gz"), "wb") as f:
            f.write(data)
        miles2 = ((e - s) * np.cos(np.radians((s // COLS + 0.5) / PER_DEG - 90))).sum() * (MI_PER_DEG / PER_DEG) ** 2
        index["states"][st["slug"]] = {"square_miles": round(float(miles2)), "bytes": len(data)}
    with open(os.path.join(a.out, "oilfield-air-index.json"), "w") as f:
        json.dump(index, f, indent=1)


if __name__ == "__main__":
    main()
