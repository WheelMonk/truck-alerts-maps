#!/usr/bin/env python3
"""Second look at opening hours: do older All The Places runs fill gaps, and why do the sources disagree?

Prints tables only and publishes nothing.

Usage: hours_runs.py region.poly osm.geojsonseq run_id [run_id ...]   (newest run first)
"""
import collections
import concurrent.futures
import os
import statistics
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from hours_coverage import DAY_BINS, GROUPS, differ_minutes, dist, parse, pct, read_atp, read_osm, read_poly, same_place

KIN = {"Gas stations", "Convenience stores"}  # one site is often mapped as either


def load(args):
    run, poly = args
    path = f"work/{run}.zip"
    url = f"https://alltheplaces-data.openaddresses.io/runs/{run}/output.zip"
    subprocess.run(["curl", "-sfL", "--retry", "5", url, "-o", path], check=True)
    out = read_atp(path, read_poly(poly), collections.Counter())
    os.remove(path)
    return out


def hours(x):
    return (x["t"].get("opening_hours") or "").strip()


def match(osm, atp, kin=False):
    """OSM id -> ATP place. Places with hours first, then nearest."""
    fam = lambda g: "fuel+store" if kin and g in KIN else g
    cells = collections.defaultdict(list)
    for a in atp:
        cells[(fam(a["g"]), int(a["p"][0] * 200), int(a["p"][1] * 200))].append(a)
    pairs = []
    for i, o in enumerate(osm):
        cx, cy = int(o["p"][0] * 200), int(o["p"][1] * 200)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for a in cells.get((fam(o["g"]), cx + dx, cy + dy), ()):
                    d = dist(o["p"], a["p"])
                    if same_place(o, a, d):
                        pairs.append((not hours(a), a["g"] != o["g"], d, i, id(a), a))
    pairs.sort(key=lambda p: p[:5])
    got, used = {}, set()
    for _, _, _, i, k, a in pairs:
        # With kin matching one site may answer for both its pumps and its store.
        if osm[i]["id"] not in got and (kin or k not in used):
            got[osm[i]["id"]] = a
            used.add(k)
    return got


def main():
    poly, src, runs = sys.argv[1], sys.argv[2], sys.argv[3:]
    osm = [o for o in read_osm(src, read_poly(poly)) if o["t"].get("name") or o["t"].get("brand")]
    with concurrent.futures.ProcessPoolExecutor(3) as ex:
        data = dict(zip(runs, ex.map(load, [(r, poly) for r in runs])))

    print("== Virginia places per run, and with hours")
    for r in runs:
        print(r, len(data[r]), sum(bool(hours(a)) for a in data[r]))
    print("\n== Chains whose count moved most between runs (spider: count per run, newest first)")
    n = {r: collections.Counter(a["t"].get("@spider") for a in data[r]) for r in runs}
    names = set().union(*n.values())
    for s in sorted(names, key=lambda s: -(max(n[r][s] for r in runs) - n[runs[0]][s]))[:30]:
        print(s, [n[r][s] for r in runs])

    # Every place from every run, newest first: a chain missing this week keeps last month's hours.
    merged, seen = [], set()
    present = [set(n[r]) for r in runs]
    for i, r in enumerate(runs):
        for a in data[r]:
            s = a["t"].get("@spider")
            if i and any(s in present[j] for j in range(i)):
                continue  # a newer run has this chain
            merged.append(a)
    print("\nmerged (newest run that has each chain):", len(merged), "with hours", sum(bool(hours(a)) for a in merged))

    M = {"newest": match(osm, data[runs[0]]), "merged": match(osm, merged), "merged, pumps and store share": match(osm, merged, True)}
    print("\n| Kind | OSM places | OSM hours | " + " | ".join("either, " + k for k in M) + " |")
    print("|---" * (3 + len(M)) + "|")
    for g in GROUPS + ["ALL"]:
        O = [o for o in osm if g in (o["g"], "ALL")]
        row = [pct(sum(bool(hours(o)) for o in O), len(O))]
        row += [pct(sum(bool(hours(o) or (o["id"] in m and hours(m[o["id"]]))) for o in O), len(O)) for m in M.values()]
        print("|", g, "|", f"{len(O):,}", "|", " | ".join(row), "|")

    print("\n== Agreement with OSM by ATP run, and by how recently the OSM place was edited")
    for r in runs:
        m = match(osm, data[r])
        for label, ok in (("all", lambda o: True), ("OSM edited 2026", lambda o: int(o["t"]["@timestamp"]) >= 1767225600), ("OSM edited before 2024", lambda o: int(o["t"]["@timestamp"]) < 1704067200)):
            D = []
            for o in osm:
                if hours(o) and o["id"] in m and hours(m[o["id"]]) and ok(o):
                    a, b = parse(hours(o)), parse(hours(m[o["id"]]))
                    if a and b:
                        D.append((a, b))
            full = [(a, b) for a, b in D if all(d is not None for d in b)]
            print(r, f"{label:24} pairs {len(D)} same {pct(sum(differ_minutes(a, b) == 0 for a, b in D), len(D))} | ATP week complete {len(full)}: same {pct(sum(differ_minutes(a, b) == 0 for a, b in full), len(full))}, within 7 h/week {pct(sum(differ_minutes(a, b) <= 420 for a, b in full), len(full))}")

    print("\n== If the app said open or closed at a given moment, how often would the two agree? (all pairs, whole week)")
    m = M["newest"]
    P = [(o["g"], parse(hours(o)), parse(hours(m[o["id"]])), o, m[o["id"]]) for o in osm if hours(o) and o["id"] in m and hours(m[o["id"]])]
    P = [p for p in P if p[1] and p[2]]
    for g in GROUPS + ["ALL"]:
        S = [100 * (1 - differ_minutes(a, b) / 10080) for q, a, b, *_ in P if g in (q, "ALL")]
        if S:
            print(f"{g:28} {len(S):5} pairs, agree {statistics.mean(S):.0f}% of the week")

    print("\n== Chains that disagree most, with samples (OSM / ATP)")
    by = collections.defaultdict(list)
    for g, a, b, o, x in P:
        by[o["t"].get("brand") or o["t"].get("name")].append((differ_minutes(a, b), hours(o), hours(x)))
    for b, L in sorted(by.items(), key=lambda kv: -sum(d > 60 for d, *_ in kv[1]))[:25]:
        bad = [x for x in L if x[0] > 60]
        print(f"{b}: {len(bad)} of {len(L)} differ; " + " || ".join(f"{p} / {q}" for _, p, q in bad[:2]))

    print("\n== Where hours changed between the two newest-but-older runs and now: samples")
    old = {a["id"]: a for a in data[runs[-1]]}
    ch = collections.Counter()
    tot = collections.Counter()
    ex = {}
    for a in data[runs[0]]:
        o = old.get(a["id"])
        if o and hours(a) and hours(o):
            s = a["t"].get("@spider")
            tot[s] += 1
            if hours(a) != hours(o):
                ch[s] += 1
                ex[s] = (hours(o), hours(a))
    for s, c in ch.most_common(20):
        print(f"{s}: {c} of {tot[s]} changed; {ex[s][0]} -> {ex[s][1]}")


if __name__ == "__main__":
    main()
