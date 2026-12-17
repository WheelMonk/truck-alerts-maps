#!/usr/bin/env python3
"""Keeps the backup camera list: every license plate camera ever seen in a state, even after it
disappears from OpenStreetMap. The app can switch to it if the live list is ever lost (for example
if DeFlock shuts down and its cameras are deleted from OpenStreetMap).

    camera_backup.py --current alpr_cameras.json [--old old_backup.json] --out backup.json

Each camera keeps its fields from the live list plus "first" and "last": the dates (YYYY-MM-DD)
it was first and last seen in OpenStreetMap. Cameras missing from the live list keep their last
known position and their old "last" date. Python standard library only.
"""
import argparse
import json
import os
import time


def load(path):
    if not path or not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def merge(current, old, today):
    kept = {c["id"]: c for c in (old or {}).get("cameras", [])}
    out = dict(kept)
    for c in current.get("cameras", []):
        prev = kept.get(c["id"], {})
        out[c["id"]] = dict(c, first=prev.get("first", today), last=today)
    cams = sorted(out.values(), key=lambda c: c["id"])
    return {
        "format": 1,
        "backup": True,
        "built": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": "Every OpenStreetMap surveillance:type=ALPR camera seen since this backup began",
        "license": "ODbL 1.0, (c) OpenStreetMap contributors",
        "live": len(current.get("cameras", [])),
        "cameras": cams,
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--current", required=True)
    ap.add_argument("--old")
    ap.add_argument("--out", required=True)
    ap.add_argument("--today", default=time.strftime("%Y-%m-%d", time.gmtime()))
    a = ap.parse_args()
    doc = merge(load(a.current), load(a.old), a.today)
    with open(a.out + ".tmp", "w", encoding="utf-8") as f:
        json.dump(doc, f, separators=(",", ":"))
    os.replace(a.out + ".tmp", a.out)
    gone = sum(1 for c in doc["cameras"] if c["last"] != a.today)
    print(f"backup: {len(doc['cameras'])} cameras ({doc['live']} live, {gone} no longer in OpenStreetMap)")


if __name__ == "__main__":
    main()
