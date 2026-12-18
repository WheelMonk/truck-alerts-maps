#!/usr/bin/env python3
"""Builds the watch list of government and surveillance aircraft the app's aircraft alerts use.

The app reads live aircraft near the truck from a free ADS-B feed (adsb.lol, airplanes.live or
adsb.fi) and looks each aircraft's ICAO hex address up in this list. One small file for the whole
country; it changes slowly, so it's rebuilt weekly.

Sources:
  1. plane-alert-db (github.com/sdr-enthusiasts/plane-alert-db, ODbL 1.0 / DbCL 1.0): a hand-kept
     list of ~17,000 notable aircraft with operator, type and a category. Gives police, DHS / CBP,
     military, intelligence (incl. the Justice Department's front companies, operator "... (DOJ)"),
     aerial survey, air ambulance and firefighting aircraft.
  2. FAA aircraft registry (registry.faa.gov ReleasableAircraft.zip, public domain): every US
     registered aircraft with its owner and Mode S hex. Adds aircraft registered to a government
     (registrant type 5: police, sheriffs, state agencies, federal agencies), every aircraft
     registered to one of the DOJ front companies named in plane-alert-db (catches ones the list
     hasn't added yet), and TV news / flight school aircraft (they circle too, so the app doesn't
     call them suspicious).
  A source that fails keeps going with the other one (the workflow then keeps the old file if the
  new one shrank a lot).

Output (in --out):
  aircraft-watchlist.json.gz  {"format":1,"aircraft":[[hex,kind,operator,type,reg],...]}
                              sorted by hex; same input -> same bytes
  aircraft-index.json         generated time, counts per kind and source, sha256 of the list
kind:
  "c"  surveillance / intelligence (plane-alert-db intelligence aircraft, DOJ / FBI front companies,
       contractors tagged ISR / surveillance / CIA front)
  "f"  federal law enforcement (DHS, CBP Air and Marine Operations, DOJ, DEA, FBI, US Marshals, ...)
  "p"  police, sheriff, state patrol
  "m"  military
  "g"  other government (state / county / city / federal agencies, not law enforcement)
  "x"  known not-surveillance that circles: air ambulance, firefighting, aerial survey, TV news,
       flight school, skydiving, state university flight programs (the app uses these to skip "circling" warnings)
operator: owner / operator name; type: aircraft model (short); reg: registration (N-number).

Usage:
  build_aircraft.py --out out/ [--work work/]
  build_aircraft.py --out out/ --plane-alert plane-alert-db.csv --faa-zip ReleasableAircraft.zip   (local test)
  build_aircraft.py --out out/ --plane-alert plane-alert-db.csv --no-faa                           (local test)
Python standard library only.
"""
import argparse
import csv
import gzip
import hashlib
import io
import json
import os
import re
import sys
import time
import urllib.request
import zipfile
from datetime import datetime, timezone

PLANE_ALERT_URL = "https://raw.githubusercontent.com/sdr-enthusiasts/plane-alert-db/main/plane-alert-db.csv"
FAA_URL = "https://registry.faa.gov/database/ReleasableAircraft.zip"
# The FAA site turns away some scripted clients; a plain browser-like agent gets the file.
BROWSER_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"

KINDS = {
    "c": "surveillance",
    "f": "federal law enforcement",
    "p": "police",
    "m": "military",
    "g": "government",
    "x": "not surveillance",
}

# Which kind wins when two sources say different things (lower = stronger).
RANK = {"c": 0, "f": 1, "p": 2, "m": 3, "g": 4, "x": 5}

POLICE_RE = re.compile(
    r"\b(POLICE|SHERIFF|SHERIFFS|STATE PATROL|HIGHWAY PATROL|PUBLIC SAFETY|LAW ENFORCEMENT|CONSTABLE|"
    r"TROOPERS?|STATE POLICE|DEPT OF PUBLIC SAFETY|DPS|MARSHALS? OFFICE|NARCOTICS|SPECIAL INVESTIGATIONS?)\b"
)
FEDERAL_LE_RE = re.compile(
    r"\b(HOMELAND SECURITY|CUSTOMS|BORDER PROTECTION|BORDER PATROL|IMMIGRATION|FEDERAL BUREAU OF INVESTIGATION|"
    r"FBI|DRUG ENFORCEMENT|DEA|US MARSHALS?|MARSHALS SERVICE|DEPARTMENT OF JUSTICE|DEPT OF JUSTICE|"
    r"US DEPT OF JUSTICE|ALCOHOL TOBACCO|ATF|SECRET SERVICE|AIR AND MARINE OPERATIONS)\b"
)
NEWS_RE = re.compile(r"\b(TELEVISION|BROADCASTING|BROADCAST|NEWS|TV|MEDIA GENERAL|NEXSTAR|SINCLAIR|TEGNA|GRAY TELEVISION)\b")
SCHOOL_RE = re.compile(r"\b(FLIGHT SCHOOL|FLIGHT TRAINING|FLIGHT ACADEMY|AVIATION ACADEMY|AERONAUTICAL UNIVERSITY|FLYING CLUB|FLIGHT CENTER|AERO CLUB|SKYDIV\w*)\b")

UNIVERSITY_RE = re.compile(r"\b(UNIVERSITY|COLLEGE|COMMUNITY COLLEGE|SCHOOL DISTRICT|BOARD OF TRUSTEES|BOARD OF REGENTS)\b")

# plane-alert-db categories
PA_COVERT_CATS = {"Oxcart"}
PA_POLICE_CATS = {"Police Forces", "UK National Police Air Service"}
PA_FEDERAL_CATS = {"Papers Please", "Coastguard"}
PA_MIL_CATS = {"USAF", "United States Navy", "United States Marine Corps", "Toy Soldiers", "Special Forces", "Gunship",
               "Other Air Forces", "Other Navies", "GAF", "RAF", "Army Air Corps", "Royal Navy Fleet Air Arm", "UAV", "Nuclear"}
PA_GOV_CATS = {"Governments", "Quango", "CAP"}
PA_BENIGN_CATS = {"Flying Doctors", "Aerial Firefighter", "Ptolemy would be proud", "Watch Me Fly",
                  "Perfectly Serviceable Aircraft", "Gas Bags", "Jump Johnny Jump"}
COVERT_TAG_RE = re.compile(r"\b(covert|surveillance|spyplane|spy plane|isr|sigint|cia front|eye in the sky|reconnaissance)\b", re.I)
# Charter airliners carrying deportees aren't watching anyone; leave them out.
SKIP_TAG_RE = re.compile(r"\b(deportation|guantanamo|gtmo|offshore detention|aggressor|air2air|tanker)\b", re.I)

CORP_SUFFIX_RE = re.compile(r"\b(LLC|L L C|INC|INCORPORATED|CORP|CORPORATION|CO|COMPANY|LTD|LP|LLP|TRUSTEE|THE)\b")


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def fetch(url, dest, ua=None, tries=4):
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": ua or "truck-alerts-maps (github.com/WheelMonk/truck-alerts-maps)"})
            with urllib.request.urlopen(req, timeout=180) as r, open(dest + ".part", "wb") as f:
                while True:
                    b = r.read(1 << 20)
                    if not b:
                        break
                    f.write(b)
            os.replace(dest + ".part", dest)
            return dest
        except Exception as e:  # noqa: BLE001 - any network failure: retry, then give up
            log(f"  {url}: {e} (try {attempt + 1}/{tries})")
            time.sleep(10 * (attempt + 1))
    raise RuntimeError(f"couldn't download {url}")


def norm_name(s):
    """Owner names for matching: upper case, no punctuation or company suffixes."""
    s = re.sub(r"\(.*?\)", " ", s.upper())
    s = re.sub(r"[^A-Z0-9 ]", " ", s)
    s = CORP_SUFFIX_RE.sub(" ", s)
    return " ".join(s.split())


def short(s, n=48):
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def title(name):
    """FAA names are all caps; "US DEPT OF JUSTICE" -> "US Dept of Justice"."""
    small = {"Of", "And", "The", "For"}
    keep = {"US", "USA", "FBI", "DEA", "ATF", "DHS", "CBP", "DPS", "TV", "FAA", "NASA", "NOAA"}
    words = name.split()
    def one(i, w):
        if w in keep:
            return w
        t = re.sub(r"'S\b", "'s", w.title())  # SHERIFF'S -> Sheriff's, not Sheriff'S
        return t.lower() if i and t in small else t
    return " ".join(one(i, w) for i, w in enumerate(words))


def hex_ok(h):
    return re.fullmatch(r"[0-9A-F]{6}", h or "") is not None


def plane_alert_kind(row):
    cat = row.get("Category", "")
    cmpg = row.get("#CMPG", "")
    tags = " ".join(row.get(k, "") for k in ("$Tag 1", "$#Tag 2", "$#Tag 3"))
    op = row.get("$Operator", "")
    if SKIP_TAG_RE.search(tags):
        return None
    if "(DOJ)" in op or cat in PA_COVERT_CATS:
        return "c"
    if cat == "Hired Gun":
        return "c" if COVERT_TAG_RE.search(tags) else None
    if cat in PA_POLICE_CATS or cmpg == "Pol":
        return "p"
    if cat in PA_FEDERAL_CATS or FEDERAL_LE_RE.search(op.upper()):
        return "f"
    if cmpg == "Mil" or cat in PA_MIL_CATS:
        return "m"
    if cmpg == "Gov" or cat in PA_GOV_CATS:
        return "g"
    if cat in PA_BENIGN_CATS:
        return "x"
    return None


def read_plane_alert(path):
    """{hex: [kind, operator, type, reg]} and the set of DOJ front company names."""
    out, fronts = {}, set()
    with open(path, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            h = (row.get("$ICAO") or "").strip().upper()
            if not hex_ok(h):
                continue
            op = (row.get("$Operator") or "").strip()
            if "(DOJ)" in op:
                n = norm_name(op)
                if n:
                    fronts.add(n)
            kind = plane_alert_kind(row)
            if kind is None:
                continue
            out[h] = [kind, short(op), short(row.get("$Type") or row.get("$ICAO Type") or "", 32), (row.get("$Registration") or "").strip().strip("?")]
    return out, fronts


def faa_rows(zip_path):
    """Yields (hex, owner name, registrant type, model, n-number) from the FAA registry zip."""
    with zipfile.ZipFile(zip_path) as z:
        names = {n.upper(): n for n in z.namelist()}
        models = {}
        if "ACFTREF.TXT" in names:
            with z.open(names["ACFTREF.TXT"]) as raw:
                r = csv.reader(io.TextIOWrapper(raw, encoding="utf-8-sig", errors="replace"))
                head = [h.strip().upper() for h in next(r)]
                ci, mi, mo = head.index("CODE"), head.index("MFR"), head.index("MODEL")
                for row in r:
                    if len(row) > max(ci, mi, mo):
                        models[row[ci].strip()] = f"{row[mi].strip().title()} {row[mo].strip()}".strip()
        with z.open(names["MASTER.TXT"]) as raw:
            r = csv.reader(io.TextIOWrapper(raw, encoding="utf-8-sig", errors="replace"))
            head = [h.strip().upper() for h in next(r)]
            ix = {k: head.index(k) for k in ("N-NUMBER", "TYPE REGISTRANT", "NAME", "MFR MDL CODE", "MODE S CODE HEX")}
            for row in r:
                if len(row) <= max(ix.values()):
                    continue
                h = row[ix["MODE S CODE HEX"]].strip().upper()
                if not hex_ok(h):
                    continue
                yield (h, " ".join(row[ix["NAME"]].split()), row[ix["TYPE REGISTRANT"]].strip(),
                       models.get(row[ix["MFR MDL CODE"]].strip(), ""), "N" + row[ix["N-NUMBER"]].strip())


def faa_kind(name, registrant, fronts):
    up = name.upper()
    n = norm_name(name)
    if n and n in fronts:
        return "c"
    if registrant == "5":  # Government
        if UNIVERSITY_RE.search(up) and not POLICE_RE.search(up):
            return "x"  # state university flight programs: training planes circle airports all day
        if FEDERAL_LE_RE.search(up):
            return "f"
        if POLICE_RE.search(up):
            return "p"
        return "g"
    if NEWS_RE.search(up) or SCHOOL_RE.search(up):
        return "x"
    return None


def merge(lists):
    """Later sources only fill gaps or make an aircraft's kind stronger (say, a front company)."""
    out = {}
    for src in lists:
        for h, v in src.items():
            old = out.get(h)
            if old is None or RANK[v[0]] < RANK[old[0]]:
                if old is not None:  # keep the better-known operator / type text from the first source
                    v = [v[0], old[1] or v[1], old[2] or v[2], old[3] or v[3]]
                out[h] = v
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--work", default="work")
    ap.add_argument("--plane-alert", help="local plane-alert-db.csv (skips the download)")
    ap.add_argument("--faa-zip", help="local ReleasableAircraft.zip (skips the download)")
    ap.add_argument("--no-faa", action="store_true")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    os.makedirs(a.work, exist_ok=True)
    status = {}

    pa, fronts = {}, set()
    try:
        path = a.plane_alert or fetch(PLANE_ALERT_URL, os.path.join(a.work, "plane-alert-db.csv"))
        pa, fronts = read_plane_alert(path)
        status["plane-alert-db"] = {"ok": True, "aircraft": len(pa), "front_companies": len(fronts)}
        log(f"plane-alert-db: {len(pa)} aircraft, {len(fronts)} DOJ front company names")
    except Exception as e:  # noqa: BLE001
        status["plane-alert-db"] = {"ok": False, "error": str(e)[:300]}
        log(f"plane-alert-db FAILED: {e}")

    faa = {}
    if not a.no_faa:
        try:
            path = a.faa_zip or fetch(FAA_URL, os.path.join(a.work, "ReleasableAircraft.zip"), ua=BROWSER_UA)
            seen = 0
            for h, name, reg_type, model, nnum in faa_rows(path):
                seen += 1
                kind = faa_kind(name, reg_type, fronts)
                if kind:
                    op = title(name) + (" (DOJ)" if kind == "c" else "")  # matched a DOJ front company
                    faa[h] = [kind, short(op), short(model, 32), nnum]
            status["faa"] = {"ok": True, "registered": seen, "aircraft": len(faa)}
            log(f"FAA registry: {seen} aircraft, {len(faa)} kept")
        except Exception as e:  # noqa: BLE001
            status["faa"] = {"ok": False, "error": str(e)[:300]}
            log(f"FAA registry FAILED: {e}")

    if not pa and not faa:
        log("No source worked; nothing written")
        sys.exit(1)

    allac = merge([pa, faa])
    rows = [[h] + v for h, v in sorted(allac.items())]
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    body = json.dumps({"format": 1, "aircraft": rows}, ensure_ascii=False, separators=(",", ":")).encode()
    sha = hashlib.sha256(body).hexdigest()
    with open(os.path.join(a.out, "aircraft-watchlist.json.gz"), "wb") as f:
        # mtime=0 and no file name: same list -> same bytes, so the workflow can skip unchanged uploads.
        with gzip.GzipFile(fileobj=f, mode="wb", mtime=0, filename="") as g:
            g.write(body)
    counts = {}
    for r in rows:
        counts[KINDS[r[1]]] = counts.get(KINDS[r[1]], 0) + 1
    index = {"generated": generated, "format": 1, "aircraft": len(rows), "kinds": counts, "sha256": sha, "sources": status}
    with open(os.path.join(a.out, "aircraft-index.json"), "w") as f:
        json.dump(index, f, indent=1)
    log(json.dumps(index, indent=1))


if __name__ == "__main__":
    main()
