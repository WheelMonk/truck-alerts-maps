#!/usr/bin/env python3
"""Builds the measured road temperature file the app's icy bridge alerts use.

Source: the road weather stations (RWIS) of about 30 states' road departments, with temperature sensors
in the pavement, as collected by the Iowa Environmental Mesonet at Iowa State University
(https://mesonet.agron.iastate.edu/api/). Its data is free for any lawful purpose, commercial included.
One request covers the whole country, so phones don't each have to ask.

Output (in --out), about 20 KB: road-temps.json.gz
  {"format":1,"made":<epoch s>,"stations":[[lat, lon, epoch s, coldest road temperature in F, ice], ...]}
ice is 1 when a sensor there reports ice, frost, snow or slush on the road, else 0.

    build_road_temps.py --out out/ [--json currents.json]   (--json: read a saved answer, no network)
Python standard library only.
"""
import argparse
import datetime as dt
import gzip
import json
import os
import sys
import urllib.request

URL = "https://mesonet.agron.iastate.edu/api/1/currents.json?networkclass=RWIS&country=US&minutes=180"
SENSORS = range(4)
# A road never differs more than this from the air: broken sensors read -30 or 170.
COLDER_THAN_AIR_F = 25
WARMER_THAN_AIR_F = 60
PLAUSIBLE_F = (-50, 160)
# "Watch" is left out: it means ice could form, not that it's there.
ICE = {"ice", "frost", "snow", "slush", "ice warning", "snow/ice warning", "snow warning", "frost warning"}
ICE_MAX_F = 34
FEWEST = 300


def read(row, now):
    """One station's [lat, lon, time, temperature, ice], or None without a believable reading."""
    try:
        at = int(dt.datetime.fromisoformat(row["utc_valid"].replace("Z", "+00:00")).timestamp())
        lat, lon = float(row["lat"]), float(row["lon"])
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    if not now - 3 * 3600 <= at <= now + 600:
        return None
    air = row.get("tmpf")
    temps, ice = [], 0
    for i in SENSORS:
        t = row.get(f"tsf{i}")
        if not isinstance(t, (int, float)) or not PLAUSIBLE_F[0] <= t <= PLAUSIBLE_F[1]:
            continue
        if isinstance(air, (int, float)) and not air - COLDER_THAN_AIR_F <= t <= air + WARMER_THAN_AIR_F:
            continue
        temps.append(t)
        if t <= ICE_MAX_F and str(row.get(f"scond{i}") or "").strip().lower() in ICE:
            ice = 1
    if not temps:
        return None
    # One sensor far colder than the others at the same place is broken, not cold.
    temps.sort()
    if len(temps) >= 3 and temps[1] - temps[0] > 15:
        temps.pop(0)
    return [round(lat, 3), round(lon, 3), at, round(temps[0], 1), ice]


def build(rows, now):
    # The same station can be in two networks; the newest reading counts.
    best = {}
    for row in rows:
        s = read(row, now)
        if s and (s[0], s[1]) not in best or s and best[(s[0], s[1])][2] < s[2]:
            best[(s[0], s[1])] = s
    return {"format": 1, "made": now, "stations": [best[k] for k in sorted(best)]}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True)
    ap.add_argument("--json", help="a saved answer instead of the network")
    ap.add_argument("--now", type=int, default=0, help="pretend time, epoch seconds (tests)")
    a = ap.parse_args()
    now = a.now or int(dt.datetime.now(dt.timezone.utc).timestamp())
    if a.json:
        with open(a.json) as f:
            rows = json.load(f)["data"]
    else:
        req = urllib.request.Request(URL, headers={"User-Agent": "road-temps/1.0"})
        with urllib.request.urlopen(req, timeout=120) as r:
            rows = json.load(r)["data"]
    data = build(rows, now)
    n = len(data["stations"])
    print(f"{len(rows)} stations, {n} with a road temperature, {sum(s[4] for s in data['stations'])} reporting ice, frost or snow")
    if n < FEWEST:
        # The last good file stays up; the app ignores readings once they're a few hours old.
        sys.exit(f"Only {n} stations: the source looks broken, nothing written.")
    os.makedirs(a.out, exist_ok=True)
    path = os.path.join(a.out, "road-temps.json.gz")
    with open(path, "wb") as f:
        f.write(gzip.compress(json.dumps(data, separators=(",", ":")).encode(), mtime=0))
    print(f"{path}: {os.path.getsize(path)} bytes")


if __name__ == "__main__":
    main()
