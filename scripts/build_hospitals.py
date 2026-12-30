#!/usr/bin/env python3
"""Which US hospitals have an emergency room, for the app's "find a hospital" voice command.

Reads Medicare's Hospital General Information (https://data.cms.gov/provider-data/dataset/xubh-q36u, public domain, no
key), which says "Emergency Services: Yes" or "No" for every hospital registered with Medicare, and gets each address's
position from the Census Bureau's geocoder (public, no key).

Psychiatric and long-term care hospitals count as "no" whatever it says: an app user looking for an emergency room needs a
general one.

Not every hospital is in it, and new or renamed ones may be missing, so the app only calls a hospital "without an
emergency room" when one of these is found close by with a name like it.

Output: hospitals.txt.gz (gzipped text), tabs between the columns, and hospitals-index.json with the counts.
  hospitals 1 <date> <number of hospitals>
  <yes or no> <name> <city> <state> <lat> <lon>     (no position: both empty)
  end

Python standard library only, and curl.
"""
import argparse
import collections
import csv
import datetime
import gzip
import io
import json
import os
import subprocess
import sys

CMS = "https://data.cms.gov/provider-data/api/1/datastore/query/xubh-q36u/0"
GEOCODER = "https://geocoding.geo.census.gov/geocoder/locations/addressbatch"
PAGE = 1000
BATCH = 1000
FIELDS = ("facility_name", "address", "citytown", "state", "zip_code", "hospital_type", "emergency_services")
# Medicare says "Yes" for many psychiatric hospitals, but that isn't an emergency room for injuries or a heart attack.
NOT_GENERAL = ("psychiatric", "long-term")


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def curl(*args, seconds=300):
    return subprocess.run(["curl", "-fsS", "--retry", "5", "--retry-all-errors", "--max-time", str(seconds), *args],
                          check=True, capture_output=True).stdout


def hospitals():
    out = []
    while True:
        page = json.loads(curl(f"{CMS}?limit={PAGE}&offset={len(out)}"))
        rows = page["results"]
        if rows and not all(f in rows[0] for f in FIELDS):
            sys.exit(f"Medicare changed its columns: {sorted(rows[0])}")
        out += rows
        if len(rows) < PAGE:
            return out


def batch_csv(rows):
    f = io.StringIO()
    w = csv.writer(f, lineterminator="\n")
    for i, r in rows:
        w.writerow([i, r["address"], r["citytown"], r["state"], r["zip_code"]])
    return f.getvalue()


def positions(answer):
    """The geocoder's answer as {row number: (lat, lon)}; rows without a match are left out."""
    out = {}
    for row in csv.reader(io.StringIO(answer)):
        if len(row) > 5 and row[2] == "Match" and "," in row[5]:
            lon, lat = map(float, row[5].split(","))
            out[int(row[0])] = (lat, lon)
    return out


def locate(rows, work):
    out = {}
    numbered = list(enumerate(rows))
    for at in range(0, len(numbered), BATCH):
        path = os.path.join(work, "addresses.csv")
        with open(path, "w", encoding="utf-8") as f:
            f.write(batch_csv(numbered[at:at + BATCH]))
        out |= positions(curl("--form", f"addressFile=@{path}", "--form", "benchmark=Public_AR_Current", GEOCODER, seconds=900).decode())
        log(f"{min(at + BATCH, len(rows))} addresses, {len(out)} found")
    return out


def clean(s):
    return " ".join((s or "").split())


def text(rows, where, date):
    lines = []
    for i, r in enumerate(rows):
        er = clean(r["emergency_services"]).lower()
        if er not in ("yes", "no"):
            continue  # not stated is not "no"
        if clean(r["hospital_type"]).lower().startswith(NOT_GENERAL):
            er = "no"
        lat, lon = where.get(i, (None, None))
        lines.append("\t".join([er, clean(r["facility_name"]), clean(r["citytown"]), r["state"],
                                "" if lat is None else f"{lat:.5f}", "" if lon is None else f"{lon:.5f}"]))
    return "\n".join([f"hospitals 1 {date} {len(lines)}", *sorted(lines, key=lambda x: x.split("\t")[3:1:-1]), "end", ""])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--work", default="work")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    os.makedirs(a.work, exist_ok=True)

    rows = hospitals()
    kinds = collections.Counter((clean(r["hospital_type"]), clean(r["emergency_services"])) for r in rows)
    log("\n".join(f"{n:5} {kind}: {er or 'not stated'}" for (kind, er), n in kinds.most_common()))
    where = locate(rows, a.work)
    date = datetime.date.today().isoformat()
    body = text(rows, where, date)
    lines = [x.split("\t") for x in body.splitlines()[1:-1]]
    index = {"format": 1, "date": date, "hospitals": len(lines), "with_emergency_room": sum(x[0] == "yes" for x in lines),
             "without": sum(x[0] == "no" for x in lines), "no_position": sum(not x[4] for x in lines)}
    log(json.dumps(index))
    # A renamed column or a geocoder that stopped answering would quietly make this useless.
    if len(lines) < 4_000 or index["without"] < 200 or index["no_position"] > len(lines) * 0.35:
        sys.exit("Far fewer hospitals or positions than expected: did a source change?")
    with open(os.path.join(a.out, "hospitals.txt.gz"), "wb") as f:
        f.write(gzip.compress(body.encode(), 9, mtime=0))
    with open(os.path.join(a.out, "hospitals-index.json"), "w") as f:
        json.dump(index, f, indent=1)


if __name__ == "__main__":
    main()
