#!/usr/bin/env python3
"""Builds speed_limits.bin for the app's speed limit sign: limits for roads where OpenStreetMap has none, and the roads
where the state reports another limit than OpenStreetMap has.

The routing graph already has OpenStreetMap's limits (maxspeed), which cover nearly every interstate but only about half
of the main highways and fewer of the smaller roads. The states report posted limits to the federal government with their
road inventory: the Highway Performance Monitoring System (HPMS), public domain, no key. Every state must report them for
the National Highway System; some (Kentucky, Iowa ...) report all their roads but local streets.

How: the roads come from the state's published routing tiles, so they are the very roads the app matches GPS to. A point
every ~40 m of road looks for the HPMS section that runs the same way beside it. A road with a route number only takes
limits from sections of the same route, when both are known; that keeps an interstate's limit off its frontage road.

Check: the same matching runs on the roads OpenStreetMap does have a limit for, and compares. A road class (as the state
reports it) is only used where at least MIN_AGREE of those miles agree, so a state that fills the field with guesses
isn't trusted.

Doubt: where a trusted class differs from OpenStreetMap's limit, the state's figure goes in the file too. The app keeps
showing OpenStreetMap's, in grey instead of black.

File format (big-endian; the app's SpeedLimitFile reads it):
    b"SPDLIM1\\n"
    i32 ways, i32 mixed ways, i32 points
    ways x i64, sorted: OpenStreetMap way id << 24 | value. value = mph, or 0x800000 | n for the mixed way number n
    mixed ways x i32: number of the first point of each; its last is the one before the next one's first
    points x (i32 latitude, i32 longitude in 1e-5 degrees, i32 mph; 0 = not known there)
A mixed way changes limit along its length: the nearest point says which holds.

Usage: build_speed_limits.py --state kentucky --routing kentucky-routing-r20261217.tar --out speed_limits.bin [--work dir]
Needs: pip install numpy shapely. Test: python3 scripts/test_build_speed_limits.py
"""
import argparse
import collections
import concurrent.futures
import gzip
import json
import math
import os
import re
import struct
import tarfile

import numpy as np
import shapely

from build_hotspots import FIPS, SIGNED, fetch_rows, log, num

STEP_M = 40          # a road is checked about this often
NEAR_M = 18          # how far an HPMS line may lie from the road
NEAR_SAME_M = 45     # ... when both carry the same route number (one line often stands for both sides of a divided road)
TURN = math.cos(math.radians(25))  # they must run the same way within this angle
MIN_AGREE = 0.80     # share of miles where OpenStreetMap has the same limit
MIN_CHECK_MI = 5     # fewer miles to compare than this: use the state's figure for all classes
MIN_SHARE = 0.7      # a road's one limit must cover this much of it
CLASSES = 7          # Valhalla road classes used: 0 motorway ... 5 unclassified, 6 residential
MIN_DIFFER_M = 200   # a road is only in doubt when the two differ on at least this much of it, or on half of it
MIXED = 0x800000
MAGIC = b"SPDLIM1\n"

Road = collections.namedtuple("Road", "way cls mph refs shape")  # mph: OpenStreetMap's, 0 = none; shape: [(lon, lat)]
Limit = collections.namedtuple("Limit", "mph cls ref line")


# ---------- roads: Valhalla 3.x tiles (baldr/graphtileheader.h, directededge.h, edgeinfo.h) ----------

def decode_shape(b):
    """A tile's road line: zigzag varints of 1e-6 degree steps, latitude first."""
    out, lat, lon, i, n = [], 0, 0, 0, len(b)
    while i < n:
        for k in (0, 1):
            v = shift = 0
            while True:
                c = b[i]
                i += 1
                v |= (c & 0x7F) << shift
                if c < 0x80:
                    break
                shift += 7
            v = ~(v >> 1) if v & 1 else v >> 1
            if k:
                lon += v
            else:
                lat += v
        out.append((lon * 1e-6, lat * 1e-6))
    return out


def tile_roads(b):
    """Every road with a class the app gets limits for, once per edge pair."""
    if not b[16:32].startswith(b"3."):
        raise ValueError(f"routing tiles are version {b[16:32]!r}, not 3.x: check the layout before using them")
    u32 = lambda at: struct.unpack_from("<I", b, at)[0]
    counts = struct.unpack_from("<Q", b, 40)[0]
    nodes, edges = counts & 0x1FFFFF, counts >> 21 & 0x1FFFFF
    info_at, text_at = u32(104), u32(108)
    e = np.frombuffer(b, "<u8", edges * 6, 272 + nodes * 32 + (u32(48) & 0x3FFFFF) * 8).reshape(-1, 6)
    use, cls = e[:, 2] >> np.uint64(40) & np.uint64(63), e[:, 2] >> np.uint64(54) & np.uint64(7)
    flags = e[:, 5] >> np.uint64(32)
    shortcut, link = flags >> np.uint64(28) & np.uint64(1), flags >> np.uint64(31) & np.uint64(1)
    auto = (e[:, 3] | e[:, 3] >> np.uint64(12)) & np.uint64(1)
    keep = (use == 0) & (cls < CLASSES) & (shortcut == 0) & (link == 0) & (auto == 1)
    offsets, first = np.unique(e[keep, 1] & np.uint64(0x1FFFFFF), return_index=True)
    for off, c in zip(offsets.tolist(), cls[keep][first].tolist()):
        at = info_at + off
        way, w1, w2 = struct.unpack_from("<III", b, at)
        names, size, more = w2 & 15, w2 >> 4 & 0xFFFF, w2 >> 28 & 3
        way |= (w1 >> 24) << 32 | (w2 >> 20 & 0xFF) << 40
        at += 12
        refs = set()
        for k in range(names):
            n = u32(at + 4 * k)
            if n >> 28 & 1 and not n >> 29 & 1:  # a route number, and not a tagged value
                t = text_at + (n & 0xFFFFFF)
                refs.add(b[t:b.index(b"\0", t)].decode("utf-8", "replace"))
        at += 4 * names
        if more:
            way |= int.from_bytes(b[at + size:at + size + more], "little") << 48
        yield Road(way, c, w1 >> 16 & 0xFF, refs, decode_shape(b[at:at + size]))


def read_roads(path):
    with tarfile.open(path) as t:
        for m in t:
            if m.name.endswith(".gph"):
                yield from tile_roads(t.extractfile(m).read())


def ref_keys(refs):
    """{"I 64", "KY 206"} -> {("I", 64), ("ST", 206)}. Anything but an interstate or US route counts as a state route:
    states sign them their own way (KY 206, FM 206, SR 206), and two such roads with one number don't run side by side."""
    found = (re.match(r"^\s*([A-Za-z][A-Za-z ]*?)[ -]*0*(\d{1,4})\b", r) for r in refs)
    return {(m[1] if m[1] in ("I", "US") else "ST", int(m[2])) for m in found if m}


def osm_mph(kph):
    """Tiles hold whole km/h: 56 is 35 mph. 255 is "no limit"."""
    return 0 if kph == 255 else int(round(kph / 1.609344 / 5) * 5) if kph else 0


# ---------- HPMS ----------

def fetch_limits(code, work):
    """A state's road sections, with or without a limit (one without must not lend its place to a neighbor's)."""
    cache = os.path.join(work, f"limits-{code}.jsonl.gz")
    fetch_rows(code, cache, "facility_type in (1, 2) AND f_system <= 6",
               "speed_limit,f_system,route_number,route_signing,simplify_preserve_topology(line, 0.00003) as line")
    out = []
    with gzip.open(cache, "rt") as f:
        for l in f:
            r = json.loads(l)
            mph = num(r.get("speed_limit")) or 0
            if not 15 <= mph <= 85 or mph % 5:
                mph = 0
            line = r.get("line") or {}
            parts = [line.get("coordinates")] if line.get("type") == "LineString" else line.get("coordinates") or []
            sign, number = SIGNED.get(num(r.get("route_signing"))), num(r.get("route_number"))
            ref = (sign, number) if sign and number else None
            out += [Limit(mph, num(r["f_system"]), ref, [tuple(p[:2]) for p in part]) for part in parts if part and len(part) > 1]
    return out


# ---------- matching ----------

def nearby(roads, limits, cell=0.02):
    """The roads in squares that HPMS lines pass through, or next to one: tiles reach far into the neighbor states."""
    have = {(math.floor(x / cell), math.floor(y / cell)) for l in limits for x, y in l.line}
    have = {(i + di, j + dj) for i, j in have for di in (-1, 0, 1) for dj in (-1, 0, 1)}
    return [r for r in roads if any((math.floor(x / cell), math.floor(y / cell)) in have for x, y in (r.shape[0], r.shape[-1]))]


def flat(lon, lat):
    """Meters on a Mercator map; true distances are these times cos(latitude)."""
    return np.radians(lon) * 6371000, np.log(np.tan(np.pi / 4 + np.radians(lat) / 2)) * 6371000


def pieces(limits):
    """The HPMS lines as single straight pieces: (start xy, end xy, number of the limit)."""
    a, b, who = [], [], []
    for i, l in enumerate(limits):
        p = np.column_stack(flat(*np.array(l.line).T))
        a.append(p[:-1])
        b.append(p[1:])
        who.append(np.full(len(p) - 1, i))
    a, b, who = np.concatenate(a), np.concatenate(b), np.concatenate(who)
    real = np.hypot(*(b - a).T) > 0.01
    return a[real], b[real], who[real]


def samples(roads):
    """Points along each road: x, y, direction, cos(latitude), meters each stands for, number of the road, lon, lat."""
    X, D, K, M, W, G = [], [], [], [], [], []
    for i, r in enumerate(roads):
        g = np.array(r.shape)
        p = np.column_stack(flat(*g.T))
        k = math.cos(math.radians(g[0, 1]))
        step = np.hypot(*np.diff(p, axis=0).T)
        at = np.concatenate([[0], np.cumsum(step)])
        total = at[-1]
        if total * k < 8:
            continue
        n = max(1, round(total * k / STEP_M))
        t = (np.arange(n) + 0.5) * total / n
        j = np.clip(np.searchsorted(at, t, side="right") - 1, 0, len(step) - 1)
        f = ((t - at[j]) / np.maximum(step[j], 1e-9))[:, None]
        X.append(p[j] + (p[j + 1] - p[j]) * f)
        D.append((p[j + 1] - p[j]) / np.maximum(step[j], 1e-9)[:, None])
        G.append(g[j] + (g[j + 1] - g[j]) * f)
        K.append(np.full(n, k))
        M.append(np.full(n, total * k / n))
        W.append(np.full(n, i))
    return [np.concatenate(v) for v in (X, D, K, M, W, G)]


def match(roads, limits):
    """For each sample: number of the HPMS section it lies on, or -1. Returns (samples, sections)."""
    X, D, K, M, W, G = samples(roads)
    a, b, who = pieces(limits)
    tree = shapely.STRtree(shapely.linestrings(np.stack([a, b], axis=1)))
    # Routes as small numbers, so whole columns can be compared.
    keys = {}
    of_limit = np.array([keys.setdefault(l.ref, len(keys)) if l.ref else -1 for l in limits])
    signed = np.array([l.ref[0] in ("I", "US") if l.ref else False for l in limits])
    refs = [{keys[k] for k in ref_keys(r.refs) if k in keys} for r in roads]
    has_refs = np.array([bool(ref_keys(r.refs)) for r in roads])
    cls = np.array([r.cls for r in roads])
    f_sys = np.array([l.cls for l in limits])
    best = np.full(len(X), -1)
    dv = (b - a) / np.hypot(*(b - a).T)[:, None]
    for lo in range(0, len(X), 200_000):
        x, d, k, w = X[lo:lo + 200_000], D[lo:lo + 200_000], K[lo:lo + 200_000], W[lo:lo + 200_000]
        s, p = tree.query(shapely.points(x), predicate="dwithin", distance=NEAR_SAME_M / k)
        same_way = np.abs((d[s] * dv[p]).sum(1)) >= TURN
        s, p = s[same_way], p[same_way]
        ap = x[s] - a[p]
        ab = b[p] - a[p]
        t = np.clip((ap * ab).sum(1) / (ab * ab).sum(1), 0, 1)
        dist = np.hypot(*(ap - ab * t[:, None]).T) * k[s]
        sec, road = who[p], w[s]
        route = of_limit[sec]
        same = np.fromiter((r in refs[i] for r, i in zip(route.tolist(), road.tolist())), bool, len(s))
        # Two different numbers: another road. A numbered interstate or US route is never an unnumbered road,
        # and an interstate-class section only fits a freeway or trunk road.
        other = ~same & (route >= 0) & (has_refs[road] | signed[sec])
        freeway = ~same & (f_sys[sec] <= 2) & (cls[road] > 1)
        ok = ~other & ~freeway & (same | (dist <= NEAR_M))
        s, sec, score = s[ok], sec[ok], dist[ok] - np.where(same[ok], 1000, 0)
        order = np.lexsort((score, s))
        s, sec = s[order], sec[order]
        u, first = np.unique(s, return_index=True)
        best[lo + u] = sec[first]
    return (X, D, K, M, W, G), best


def agreement(roads, limits, smp, best):
    """{HPMS class: [miles that agree, miles compared]} on roads OpenStreetMap has a limit for."""
    M, W = smp[3] / 1609.344, smp[4]
    osm = np.array([osm_mph(r.mph) for r in roads])[W]
    fed = np.where(best >= 0, np.array([l.mph for l in limits])[best], 0)
    cls = np.array([l.cls for l in limits])[best]
    both = (osm > 0) & (fed > 0)
    return {c: [float(M[both & (cls == c) & (osm == fed)].sum()), float(M[both & (cls == c)].sum())] for c in range(1, 7)}


def trusted(agree):
    """The HPMS classes to use."""
    good, seen = (sum(v[i] for v in agree.values()) for i in (0, 1))
    whole = seen >= MIN_CHECK_MI and good / seen >= MIN_AGREE
    return {c for c, (g, n) in agree.items() if (g / n >= MIN_AGREE if n >= MIN_CHECK_MI else whole)}


def way_limits(roads, limits, smp, best, use):
    """{way id: mph, or [(lat, lon, mph)] where it changes} for roads without a limit in OpenStreetMap,
    and for roads where it differs from OpenStreetMap's (0 where they agree)."""
    _, _, _, M, W, G = smp
    mph = np.array([l.mph if l.cls in use else 0 for l in limits] + [0])[best]
    osm = np.array([osm_mph(r.mph) for r in roads])[W]
    mph = np.where(mph == osm, 0, mph)
    way = np.array([r.way for r in roads])[W]
    idx = np.flatnonzero(mph > 0)
    idx = np.flatnonzero(np.isin(way, way[idx]))
    idx = idx[np.argsort(way[idx], kind="stable")]
    out = {}
    if not len(idx):
        return out
    for part in np.split(idx, np.flatnonzero(np.diff(way[idx])) + 1):
        v, m = mph[part], M[part]
        got = set(v[v > 0].tolist())
        if not got:
            continue
        # Where one limit ends and the next starts, the two sources are often a few meters apart: that's no doubt.
        if (osm[part] > 0).all() and m[v > 0].sum() < min(MIN_DIFFER_M, m.sum() / 2):
            continue
        if len(got) == 1 and m[v > 0].sum() >= MIN_SHARE * m.sum():
            out[int(way[part[0]])] = got.pop()
        else:
            out[int(way[part[0]])] = [(round(la, 5), round(lo, 5), int(x)) for (lo, la), x in zip(G[part].tolist(), v.tolist())]
    return out


def write(ways, path):
    rows, starts, points = [], [], []
    for w in sorted(ways):
        v = ways[w]
        if isinstance(v, list):
            rows.append(w << 24 | MIXED | len(starts))
            starts.append(len(points))
            points += v
        else:
            rows.append(w << 24 | v)
    with open(path, "wb") as f:
        f.write(MAGIC + struct.pack(">iii", len(rows), len(starts), len(points)))
        f.write(np.array(rows, ">i8").tobytes() + np.array(starts, ">i4").tobytes())
        f.write(np.array([(round(a * 1e5), round(o * 1e5), m) for a, o, m in points], ">i4").tobytes())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--state", required=True)
    ap.add_argument("--routing", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--work", default="work")
    a = ap.parse_args()
    os.makedirs(a.work, exist_ok=True)
    code = next(c for c, (n, _) in FIPS.items() if n.lower().replace(" ", "-") == a.state)
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(fetch_limits, code, a.work)
        roads = list(read_roads(a.routing))
        limits = waiting.result()
    log(f"{len(roads)} road pieces, {len(limits)} HPMS sections, {sum(l.mph > 0 for l in limits)} with a limit")
    if not any(l.mph for l in limits):
        raise SystemExit("HPMS has no speed limits for this state")
    roads = nearby(roads, limits)
    smp, best = match(roads, limits)
    agree = agreement(roads, limits, smp, best)
    use = trusted(agree)
    for c, (g, n) in agree.items():
        print(f"class {c}: {n:7.0f} mi to compare, {100 * g / n if n else 0:3.0f}% agree{'' if c in use else '  NOT USED'}")
    ways = way_limits(roads, limits, smp, best, use)
    write(ways, a.out)
    M, W = smp[3] / 1609.344, smp[4]
    cls = np.array([r.cls for r in roads])[W]
    osm = np.array([osm_mph(r.mph) for r in roads])[W]
    has = osm > 0
    fed_mph = np.array([l.mph if l.cls in use else 0 for l in limits] + [0])[best]
    fed = ~has & (fed_mph > 0)
    for c, name in enumerate(("motorway", "trunk", "primary", "secondary", "tertiary", "unclassified", "residential")):
        t = M[cls == c].sum()
        if t:
            print(f"{name:12s} {t:7.0f} mi: {100 * M[has & (cls == c)].sum() / t:3.0f}% had a limit, "
                  f"{100 * M[(has | fed) & (cls == c)].sum() / t:3.0f}% now")
    off = has & (fed_mph > 0) & (fed_mph != osm)
    print(f"{M[off].sum():.0f} mi where OpenStreetMap has another limit than a trusted class, of {M[has & (fed_mph > 0)].sum():.0f} compared")
    print(f"{len(ways)} roads, {sum(isinstance(v, list) for v in ways.values())} of them with changing limits, "
          f"{os.path.getsize(a.out)} bytes")


if __name__ == "__main__":
    main()
