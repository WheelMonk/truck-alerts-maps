#!/usr/bin/env python3
"""Builds radio_frequencies.json.gz, the list of licensed two-way radio transmitters in each state.

The app uses it for its nearby frequencies report: "what's assigned around me, and who uses it"
(police, fire, county, school bus, utility, business...), on screen or read aloud.

Source: FCC Universal Licensing System (ULS), the weekly "complete" file for private land mobile
radio, l_LMpriv.zip (public data, US government work):
    https://data.fcc.gov/download/pub/uls/complete/l_LMpriv.zip   (about 430 MB, refreshed Sundays)
It's a zip of pipe-separated .dat files; the ones used here (field numbers from 1, as in the FCC's
"Public Access Database Definitions"):
    HD  license header:  2 system id, 5 call sign, 6 status (A = active), 7 radio service code, 9 expires
    EN  entity:          2 system id, 6 entity type (L = licensee), 8 name, 9/11 first/last name,
                         24 applicant type (G = governmental entity, C = corporation, I = individual...)
    LO  location:        2 system id, 7 location type (F = fixed), 9 location number, 12 address,
                         13 city, 14 county, 15 state, 20-23 latitude d/m/s/N-S, 24-27 longitude d/m/s/E-W
    FR  frequency:       2 system id, 7 location number, 8 antenna number, 9 station class (FB base,
                         FB2 repeater, FX1 control...), 11 frequency in MHz, 16 power output (W), 17 ERP (W)
    EM  emission:        2 system id, 6 location number, 7 antenna number, 8 frequency, 10 emission
                         designator (11K2F3E analog FM, 8K10F1E P25, 7K60FXE DMR...)

What's kept: active licenses; fixed transmitter sites with coordinates (base stations, repeaters and
control stations, station classes FB* and FX*; mobiles and handhelds have no fixed place);
frequencies from 25 to 1000 MHz (what scanners hear). Each site goes into the state the FCC lists
for it. Not in ULS: federal agencies (licensed through NTIA), and trunked system talkgroups.

File (format 1):
    {"format": 1, "state": "VA", "data_date": "Sun Dec 13 09:24:05 EST 2026",
     "names": ["FAIRFAX COUNTY", ...],
     "sites": [[lat, lon, name index, call sign, radio service, applicant type, city, county,
                [[MHz, station classes "FB FB2", emission designators "11K2F3E 8K10F1E", ERP or power W], ...]], ...]}

Usage:
  build_frequencies.py --zip l_LMpriv.zip --out out/ [--states virginia,maryland]
  build_frequencies.py --download --work work/ --out out/       (downloads the zip first)
Writes out/<slug>.json.gz for each state. Python standard library only.
"""
import argparse
import gzip
import io
import json
import os
import sys
import time
import urllib.request
import zipfile

URL = "https://data.fcc.gov/download/pub/uls/complete/l_LMpriv.zip"
UA = "TruckAlertsMaps/1.0 (frequency builder; github.com/WheelMonk/truck-alerts-maps)"
MIN_MHZ = 25.0
MAX_MHZ = 1000.0
KEEP_CLASSES = ("FB", "FX")
MAX_EMISSIONS = 3

STATES = {
    "AL": "alabama", "AK": "alaska", "AZ": "arizona", "AR": "arkansas", "CA": "california",
    "CO": "colorado", "CT": "connecticut", "DE": "delaware", "DC": "district-of-columbia",
    "FL": "florida", "GA": "georgia", "HI": "hawaii", "ID": "idaho", "IL": "illinois",
    "IN": "indiana", "IA": "iowa", "KS": "kansas", "KY": "kentucky", "LA": "louisiana",
    "ME": "maine", "MD": "maryland", "MA": "massachusetts", "MI": "michigan", "MN": "minnesota",
    "MS": "mississippi", "MO": "missouri", "MT": "montana", "NE": "nebraska", "NV": "nevada",
    "NH": "new-hampshire", "NJ": "new-jersey", "NM": "new-mexico", "NY": "new-york",
    "NC": "north-carolina", "ND": "north-dakota", "OH": "ohio", "OK": "oklahoma", "OR": "oregon",
    "PA": "pennsylvania", "RI": "rhode-island", "SC": "south-carolina", "SD": "south-dakota",
    "TN": "tennessee", "TX": "texas", "UT": "utah", "VT": "vermont", "VA": "virginia",
    "WA": "washington", "WV": "west-virginia", "WI": "wisconsin", "WY": "wyoming",
}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def download(work, tries=4):
    os.makedirs(work, exist_ok=True)
    path = os.path.join(work, "l_LMpriv.zip")
    for i in range(tries):
        try:
            req = urllib.request.Request(URL, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=120) as r, open(path + ".part", "wb") as f:
                while True:
                    b = r.read(1 << 20)
                    if not b:
                        break
                    f.write(b)
            os.replace(path + ".part", path)
            return path
        except Exception as e:  # noqa: BLE001 - retry any network failure
            log(f"download failed ({e}), try {i + 1} of {tries}")
            time.sleep(30 * (i + 1))
    raise SystemExit("could not download " + URL)


def rows(z, name):
    """Yields each record of a .dat file as a list of fields (index 0 = field 1)."""
    with z.open(name) as raw:
        for line in io.TextIOWrapper(raw, encoding="latin-1", newline=""):
            line = line.rstrip("\r\n")
            if line:
                yield line.split("|")


def dms(d, m, s, hemi):
    try:
        v = float(d) + float(m or 0) / 60 + float(s or 0) / 3600
    except ValueError:
        return None
    return -v if hemi in ("S", "W") else v


def mhz_key(text):
    try:
        return round(float(text), 5)
    except ValueError:
        return None


def build(zip_path, want=None):
    """Returns {state code: file dict}."""
    z = zipfile.ZipFile(zip_path)
    data_date = ""
    if "counts" in z.namelist():
        first = z.read("counts").decode("latin-1").splitlines()[0]
        data_date = first.split(":", 1)[-1].strip()

    lic = {}  # system id -> [call sign, service]
    for f in rows(z, "HD.dat"):
        if len(f) > 6 and f[5] == "A":
            lic[f[1]] = [f[4], f[6]]
    log(f"HD: {len(lic)} active licenses")

    names = {}  # system id -> (name, applicant type)
    for f in rows(z, "EN.dat"):
        if len(f) > 23 and f[5] == "L" and f[1] in lic:
            name = f[7].strip() or " ".join(x for x in (f[8].strip(), f[10].strip()) if x)
            names[f[1]] = (" ".join(name.split()), f[23].strip())
    log(f"EN: {len(names)} licensee names")

    locs = {}  # (system id, location number) -> [lat, lon, city, county, state]
    for f in rows(z, "LO.dat"):
        if len(f) < 27 or f[6] != "F" or f[1] not in lic:
            continue
        st = f[14].strip().upper()
        if st not in STATES or (want and st not in want):
            continue
        lat = dms(f[19], f[20], f[21], f[22])
        lon = dms(f[23], f[24], f[25], f[26])
        if lat is None or lon is None or lat == 0 or lon == 0:
            continue
        if lon > 0:  # a few US sites are filed without the W
            lon = -lon
        locs[(f[1], f[8])] = [round(lat, 5), round(lon, 5), f[12].strip().title(), f[13].strip().title(), st]
    log(f"LO: {len(locs)} fixed sites with coordinates")

    freqs = {}  # (system id, location) -> {(MHz, class): [power, set of emission keys]}
    em_keys = {}  # (system id, location, antenna, MHz) -> list of emission sets to fill
    for f in rows(z, "FR.dat"):
        if len(f) < 17:
            continue
        key = (f[1], f[6])
        if key not in locs:
            continue
        cls = f[8].strip().upper()
        if not cls.startswith(KEEP_CLASSES):
            continue
        mhz = mhz_key(f[10])
        if mhz is None or not (MIN_MHZ <= mhz <= MAX_MHZ):
            continue
        power = 0.0
        for v in (f[16], f[15]):  # ERP first, then transmitter output
            try:
                power = float(v)
                break
            except ValueError:
                pass
        site = freqs.setdefault(key, {})
        entry = site.get((mhz, cls))
        if entry is None:
            entry = site[(mhz, cls)] = [power, set()]
        else:
            entry[0] = max(entry[0], power)
        em_keys.setdefault((f[1], f[6], f[7], mhz), []).append(entry[1])
    log(f"FR: {sum(len(s) for s in freqs.values())} frequencies at {len(freqs)} sites")

    for f in rows(z, "EM.dat"):
        if len(f) < 10:
            continue
        mhz = mhz_key(f[7])
        targets = em_keys.get((f[1], f[5], f[6], mhz))
        if targets and f[9].strip():
            for t in targets:
                t.add(f[9].strip().upper())
    em_keys.clear()

    out = {}
    for (sid, loc), site in freqs.items():
        lat, lon, city, county, st = locs[(sid, loc)]
        call, service = lic[sid]
        name, applicant = names.get(sid, ("", ""))
        state = out.setdefault(st, {"names": {}, "sites": []})
        idx = state["names"].setdefault(name, len(state["names"]))
        merged = {}  # one row per frequency, even when it's filed under several station classes
        for (mhz, cls), (power, ems) in site.items():
            m = merged.setdefault(mhz, [set(), 0.0, set()])
            m[0].add(cls)
            m[1] = max(m[1], power)
            m[2] |= ems
        fl = [[mhz, " ".join(sorted(c)), " ".join(sorted(e)[:MAX_EMISSIONS]), round(p, 1)]
              for mhz, (c, p, e) in sorted(merged.items())]
        state["sites"].append([lat, lon, idx, call, service, applicant, city, county, fl])

    files = {}
    for st, s in out.items():
        s["sites"].sort(key=lambda x: (x[0], x[1], x[3]))
        files[st] = {
            "format": 1, "state": st, "source": "FCC ULS l_LMpriv", "data_date": data_date,
            "names": list(s["names"].keys()), "sites": s["sites"],
        }
    return files


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--zip", help="l_LMpriv.zip already on disk")
    ap.add_argument("--download", action="store_true", help="download l_LMpriv.zip into --work first")
    ap.add_argument("--work", default="work")
    ap.add_argument("--out", required=True)
    ap.add_argument("--states", default="all", help="all, or state slugs separated by commas")
    a = ap.parse_args()

    if a.states.strip() in ("", "all"):
        want = None
    else:
        slugs = {s.strip() for s in a.states.split(",") if s.strip()}
        by_slug = {v: k for k, v in STATES.items()}
        unknown = slugs - set(by_slug)
        if unknown:
            raise SystemExit("unknown states: " + ", ".join(sorted(unknown)))
        want = {by_slug[s] for s in slugs}

    path = a.zip or (download(a.work) if a.download else None)
    if not path:
        raise SystemExit("give --zip or --download")
    files = build(path, want)
    os.makedirs(a.out, exist_ok=True)
    for st, data in sorted(files.items()):
        dest = os.path.join(a.out, STATES[st] + ".json.gz")
        body = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        # mtime=0 so an unchanged list gives the same bytes (the workflow skips unchanged uploads)
        with open(dest, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, filename="") as g:
            g.write(body)
        n = sum(len(x[8]) for x in data["sites"])
        log(f"{STATES[st]}: {len(data['sites'])} sites, {n} frequencies, {os.path.getsize(dest) // 1024} KB")


if __name__ == "__main__":
    main()
