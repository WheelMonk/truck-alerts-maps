#!/usr/bin/env python3
"""Merges mmWave reports from the app into the master tower file other phones download.

Each report is a GitHub issue labelled "mmwave-report" whose body holds one JSON block:
    {"format": 1, "phone": "<random id per install>",
     "towers": [{"lat": 37.5401, "lon": -77.4302, "plmn": "311480", "kind": "cell", "seen": 4}, ...]}
  * lat/lon are rounded by the app to 4 decimals (about 10 m); there are no times or routes.
  * kind is "cell" (the phone named an mmWave cell) or "area" (5G+ with wide carriers; see the app's
    MmWaveSignal), seen is how many times that phone saw it.

Two files come out (release "mmwave-master"):
  * mmwave-towers.json.gz, what phones download, kept small (about 45 bytes a tower before gzip):
        {"format": 2, "updated": "2026-12-17", "towers": [[37.5401, -77.4302, "311480", 0, 3], ...]}
    each tower is [lat, lon, carrier code, 0 = named cell / 1 = 5G+ area, number of phones].
  * mmwave-state.json, only for this script: every tower with its report count and the phone ids
    that reported it, so the next run can keep counting phones once each. Phones never download it.
A report point joins an existing tower of the same carrier within SAME_TOWER_M (cell) or
AREA_MERGE_M (area); the tower moves to the average of its reports. "phones" counts different
install ids, so one phone repeating itself can't make a tower look busier.

Checks before anything is merged: valid JSON, US box, known 6-digit carrier code, at most
MAX_POINTS points per report and MAX_REPORTS_PER_PHONE reports per phone per run.

Usage:
  mmwave_master.py --state state.json --issues issues.json --out towers.json --done done.txt
    (state.json is read, then rewritten with the new state)
    issues.json: [{"number": 12, "body": "..."}] (from gh api). done.txt gets the issue numbers handled
    (merged or rejected) with a short reason each, for the workflow to close them.
Python standard library only.
"""
import argparse
import datetime
import json
import math
import re
import sys

SAME_TOWER_M = 75.0
AREA_MERGE_M = 300.0
MAX_POINTS = 500
MAX_REPORTS_PER_PHONE = 5
US_BOX = (-180.0, 17.5, -64.0, 72.0)
PLMN = re.compile(r"^31[0-6]\d{3}$")

CARRIERS = {
    "AT&T": ["310410", "310280", "310150", "310170", "310380", "310560", "310680", "310980", "313100"],
    "T-Mobile": ["310260", "310160", "310200", "310210", "310220", "310230", "310240", "310250", "310270",
                 "310310", "310490", "310660", "310800", "311490", "311660", "311882", "312250"],
    "Verizon": ["311480", "311481", "311482", "311483", "311484", "311485", "311486", "311487", "311488",
                "311489", "310004", "310010", "310012", "310013", "311110", "311270", "311390"],
    "Dish": ["313340", "313350", "313360", "313370", "313380", "313390"],
    "UScellular": ["311580", "311588"],
}
CARRIER_OF = {p: n for n, ps in CARRIERS.items() for p in ps}


def dist_m(a_lat, a_lon, b_lat, b_lon):
    k = math.pi / 180
    x = (b_lon - a_lon) * k * math.cos((a_lat + b_lat) / 2 * k)
    return 6371000.0 * math.hypot(x, (b_lat - a_lat) * k)


def parse_report(body):
    """Issue body -> report dict, or raises ValueError with a short reason."""
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", body or "", re.S) or re.search(r"(\{.*\})", body or "", re.S)
    if not m:
        raise ValueError("no JSON block")
    try:
        r = json.loads(m.group(1))
    except json.JSONDecodeError as e:
        raise ValueError(f"bad JSON: {e.msg}")
    if r.get("format") != 1 or not isinstance(r.get("towers"), list):
        raise ValueError("not an mmWave report (format 1)")
    phone = str(r.get("phone", ""))[:64]
    if not re.fullmatch(r"[A-Za-z0-9-]{8,64}", phone):
        raise ValueError("missing phone id")
    if len(r["towers"]) > MAX_POINTS:
        raise ValueError(f"more than {MAX_POINTS} points")
    pts = []
    for t in r["towers"]:
        try:
            lat, lon = float(t["lat"]), float(t["lon"])
            plmn = str(t["plmn"])
            kind = t.get("kind", "cell")
            seen = max(1, min(int(t.get("seen", 1)), 1000))
        except (KeyError, TypeError, ValueError):
            raise ValueError("bad point")
        if not (US_BOX[0] <= lon <= US_BOX[2] and US_BOX[1] <= lat <= US_BOX[3]):
            continue  # outside the US: skipped, not an error
        if not PLMN.match(plmn) or kind not in ("cell", "area"):
            raise ValueError("bad carrier code or kind")
        pts.append({"lat": round(lat, 4), "lon": round(lon, 4), "plmn": plmn, "kind": kind, "seen": seen})
    return phone, pts


def merge(towers, phone, pts):
    """Adds one phone's points to towers (list of internal dicts). Returns how many new towers."""
    added = 0
    for p in pts:
        radius = AREA_MERGE_M if p["kind"] == "area" else SAME_TOWER_M
        best, best_d = None, None
        for t in towers:
            if t["plmn"] != p["plmn"]:
                continue
            d = dist_m(t["lat"], t["lon"], p["lat"], p["lon"])
            if d <= radius and (best_d is None or d < best_d):
                best, best_d = t, d
        if best is None:
            towers.append({"lat": p["lat"], "lon": p["lon"], "plmn": p["plmn"], "n": 1, "phones": [phone],
                           "kind": p["kind"]})
            added += 1
            continue
        n = min(best["n"], 50)  # capped so towers can still drift toward newer reports
        best["lat"] = (best["lat"] * n + p["lat"]) / (n + 1)
        best["lon"] = (best["lon"] * n + p["lon"]) / (n + 1)
        best["n"] += 1
        if phone not in best["phones"] and len(best["phones"]) < MAX_PHONE_IDS:
            best["phones"].append(phone)
        if p["kind"] == "cell":
            best["kind"] = "cell"  # a named cell beats an area guess
    return added


MAX_PHONE_IDS = 50  # per tower in the state file; past that the phone count just stops growing


def load_state(path):
    try:
        m = json.load(open(path))
    except (OSError, json.JSONDecodeError):
        return []
    return [{"lat": t["lat"], "lon": t["lon"], "plmn": t["plmn"], "n": t.get("n", 1),
             "phones": list(t.get("phones", [])), "kind": t.get("kind", "cell")} for t in m.get("towers", [])]


def ordered(towers):
    return sorted(towers, key=lambda t: (round(t["lat"], 4), round(t["lon"], 4)))


def state_document(towers):
    return {"format": 1, "towers": [dict(t, lat=round(t["lat"], 6), lon=round(t["lon"], 6),
                                         phones=sorted(t["phones"])[:MAX_PHONE_IDS]) for t in ordered(towers)]}


def public_document(towers):
    rows = [[round(t["lat"], 4), round(t["lon"], 4), t["plmn"], 0 if t["kind"] == "cell" else 1, len(t["phones"])]
            for t in ordered(towers)]
    return {"format": 2, "updated": datetime.date.today().isoformat(),
            "note": "mmWave towers found by Truck Alerts phones: [lat, lon, carrier code, 0 cell / 1 5G+ area, phones].",
            "towers": rows}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--state", required=True)
    ap.add_argument("--issues", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--done", required=True)
    a = ap.parse_args()

    towers = load_state(a.state)
    before = len(towers)
    per_phone = {}
    done = []
    for issue in sorted(json.load(open(a.issues)), key=lambda i: i["number"]):
        try:
            phone, pts = parse_report(issue.get("body"))
        except ValueError as e:
            done.append(f"{issue['number']} rejected: {e}")
            continue
        per_phone[phone] = per_phone.get(phone, 0) + 1
        if per_phone[phone] > MAX_REPORTS_PER_PHONE:
            done.append(f"{issue['number']} rejected: too many reports from one phone today")
            continue
        added = merge(towers, phone, pts)
        done.append(f"{issue['number']} merged: {len(pts)} points, {added} new towers")
    with open(a.out, "w") as f:
        json.dump(public_document(towers), f, separators=(",", ":"))
    with open(a.state, "w") as f:
        json.dump(state_document(towers), f, separators=(",", ":"))
    with open(a.done, "w") as f:
        f.write("\n".join(done) + ("\n" if done else ""))
    print(f"{before} -> {len(towers)} towers; {len(done)} reports handled", file=sys.stderr)


if __name__ == "__main__":
    main()
