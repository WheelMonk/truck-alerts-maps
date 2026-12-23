#!/usr/bin/env python3
"""Public land roads and trails for the app's map (public_land_trails.json.gz), one line per trail.

Source: the layers federal land agencies publish in the shared MAPLand Act format (allowed uses,
season, surface; all agencies due by April 2027). SOURCES lists the ones read now: the U.S. Fish
and Wildlife Service's national wildlife refuge roads and trails (US government work, no key).

The base map already draws OpenStreetMap's roads and paths, so an agency line is never drawn next to
the same road from OpenStreetMap. Each agency line is walked in 10 m steps and compared with the
OpenStreetMap ways around it by distance, direction, kind (road or path) and name or number:
  matched   same road: the agency's details go on OpenStreetMap's own line (its geometry is used)
  added     nothing like it in OpenStreetMap: the agency's line is drawn, once
  unclear   parallel tracks, or a similar line 25-60 m away: not drawn, goes on the review list
  repeat    the agency lists the same line twice (or as both a road and a trail): the first is kept
Water trails are left out (this is a truck map).

Two steps, because the agency data is national and OpenStreetMap is read state by state:
  build_trails.py fetch --out agency            agency/<slug>.geojson per state that has any
  osmium tags-filter region.osm.pbf w/highway -o hw.osm.pbf
  osmium export hw.osm.pbf -f geojsonseq -a type,id --geometry-types=linestring -o hw.geojsonseq
  build_trails.py match --agency agency/virginia.geojson --osm hw.geojsonseq \\
      --out virginia.json.gz --review virginia-review.geojson
Test: python3 scripts/test_build_trails.py
"""
import argparse
import collections
import gzip
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request

import build_cell_sites as geo  # Census state outlines, point in polygon

FWS = "https://services.arcgis.com/QVENGdaPbd4LUkLV/arcgis/rest/services"
SOURCES = [
    {"id": "fws-roads", "url": f"{FWS}/FWS_MAPLand_Roads/FeatureServer/0", "road": True},
    {"id": "fws-trails", "url": f"{FWS}/FWS_MAPLand_Trails/FeatureServer/0", "road": False},
]
PAGE = 1000

STEP_M = 10.0
MATCH_M = 25.0      # an OpenStreetMap line this close, going the same way, is the same road
OTHER_KIND_M = 10.0  # ... or this close when one is a road and the other a path
NEAR_M = 60.0       # a similar line this close might be the same road drawn badly: review
ANGLE = 30.0
NEAR_ANGLE = 20.0
SAME_SPOT_M = 6.0   # two ways whose nearest points are this close are one line split in two
CLEAR_M = 8.0       # the nearest line must beat a parallel one by this much
REPEAT_M = 12.0
CELL = 0.001        # degrees; bigger than NEAR_M everywhere south of 57 N (more cells searched north)

NOT_ROADS = {"proposed", "construction", "abandoned", "razed", "disused", "planned", "dismantled", "platform",
             "rest_area", "services", "bus_stop", "corridor", "elevator", "raceway"}
PATHS = {"path", "footway", "cycleway", "bridleway", "steps", "pedestrian"}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def text(v):
    s = "" if v is None else re.sub(r"\s+", " ", str(v)).strip()
    return "" if s.lower() in ("null", "none", "unknown", "n/a") else s


# ---------------------------------------------------------------- what the agency's words mean

def kind_of(allowed):
    """(kind, uses): truck, atv, foot, water, or unknown when the agency lists nothing."""
    raw = text(allowed)
    if not raw or "not available" in raw.lower():
        return "unknown", []
    uses = [u.strip() for u in raw.split("|") if u.strip()]
    low = [u.lower() for u in uses]
    if any(re.search(r"passenger|high.?clearance|\btruck\b|highway vehicle|^motor vehicle|4wd|four.wheel", u) for u in low):
        return "truck", uses
    if any(re.search(r"\batv\b|\butv\b|\bohv\b|\bohrv\b|motorcycle|off.highway", u) for u in low):
        return "atv", uses
    water = [bool(re.search(r"canoe|kayak|watercraft|boat|raft|paddle", u)) for u in low]
    return ("water" if all(water) else "foot"), uses


DATES = r"(\d{1,2})/(\d{1,2})\s*[-\u2013]\s*(\d{1,2})/(\d{1,2})"


def season_of(raw, kind):
    """(words, dates): dates is [[first, last], ...] as MMDD, only when the whole text is plain dates that
    apply to this kind of use; anything else stays words, never guessed."""
    s = text(raw)
    if not s or "not available" in s.lower():
        return "", None

    def span(m):
        a = [int(x) for x in m]
        ok = all(1 <= a[i] <= 12 and 1 <= a[i + 1] <= 31 for i in (0, 2))
        return [a[0] * 100 + a[1], a[2] * 100 + a[3]] if ok else None

    m = re.fullmatch(r"open\s+" + DATES + r"\.?", s, re.I)
    if m:
        r = span(m.groups())
        return s, [r] if r else None
    spans = []
    for part in s.split("|"):
        m = re.fullmatch(r"(.+?)\s*=\s*(?:open\s+)?" + DATES, part.strip(), re.I)
        if not m:
            return s, None
        use = kind_of(m.group(1))[0]
        r = span(m.groups()[1:])
        if r is None:
            return s, None
        if use == kind:
            spans.append(r)
    # Uses with different dates (say, walking and biking) stay words.
    return s, [spans[0]] if spans and all(x == spans[0] for x in spans) else None


# ---------------------------------------------------------------- fetch

def get(url, params, tries=5):
    q = url + "?" + urllib.parse.urlencode(params)
    for i in range(tries):
        try:
            req = urllib.request.Request(q, headers={"User-Agent": "truck-alerts-maps"})
            with urllib.request.urlopen(req, timeout=120) as r:
                d = json.load(r)
            # ArcGIS reports errors inside a 200 answer.
            if "error" in d:
                raise RuntimeError(d["error"])
            return d
        except Exception as e:  # noqa: BLE001 - any failure is worth another try
            if i == tries - 1:
                raise
            log(f"retrying after: {e}")
            time.sleep(10 * (i + 1))


def fetch_layer(src):
    url = src["url"] + "/query"
    want = get(url, {"where": "1=1", "returnCountOnly": "true", "f": "json"})["count"]
    feats = []
    while len(feats) < want:
        page = get(url, {"where": "1=1", "outFields": "*", "outSR": 4326, "geometryPrecision": 6, "f": "geojson",
                         "orderByFields": "OBJECTID", "resultOffset": len(feats), "resultRecordCount": PAGE})["features"]
        if not page:
            break
        feats += page
    # Half a layer would quietly drop trails from the map, so stop instead.
    if not want or len(feats) != want:
        raise RuntimeError(f"{src['id']}: got {len(feats)} of {want} lines")
    log(f"{src['id']}: {want:,} lines")
    return feats


def lines_of(g):
    if not g:
        return []
    parts = [g["coordinates"]] if g["type"] == "LineString" else g["coordinates"] if g["type"] == "MultiLineString" else []
    return [[(p[0], p[1]) for p in part] for part in parts if len(part) >= 2]


class States:
    def __init__(self, outlines, slugs):
        self.items = [(slugs[n], r, geo.bbox(r)) for n, r in outlines.items() if n in slugs]

    def at(self, p):
        for slug, rings, (x0, y0, x1, y1) in self.items:
            if x0 <= p[0] <= x1 and y0 <= p[1] <= y1 and geo.inside(rings, *p):
                return slug
        return None

    def nearest(self, p, limit_m=30000):
        """For piers, islands and coasts just outside the simplified outline."""
        best = (limit_m, None)
        for slug, rings, (x0, y0, x1, y1) in self.items:
            if not (x0 - 1 <= p[0] <= x1 + 1 and y0 - 1 <= p[1] <= y1 + 1):
                continue
            d = min(dist(p, q) for r in rings for q in r)
            best = min(best, (d, slug), key=lambda t: t[0])
        return best[1]

    def split(self, line):
        """{slug: [lines]}: a line crossing a border goes to each state for its own part only."""
        probe = {self.at(line[0]), self.at(line[len(line) // 2]), self.at(line[-1])}
        if len(probe) == 1:
            s = probe.pop() or self.nearest(line[len(line) // 2])
            return {s: [line]} if s else {}
        marks = [self.at(p) for p in line]
        known = next(m for m in marks if m)
        out, cur, slug = collections.defaultdict(list), [], None
        for p, m in zip(line, marks):
            m = m or slug or known
            if m != slug and cur:
                cur.append(p)
                out[slug].append(cur)
                cur = []
            slug = m
            cur.append(p)
        if len(cur) >= 2:
            out[slug].append(cur)
        return out


def cmd_fetch(a):
    states = json.load(open(a.states_file))["states"]
    os.makedirs(a.work, exist_ok=True)
    os.makedirs(a.out, exist_ok=True)
    where = States(geo.census_outlines(a.work), {s["name"]: s["slug"] for s in states})
    per = collections.defaultdict(list)
    outside, tokens, seasons = 0, collections.Counter(), collections.Counter()
    for src in SOURCES:
        for f in fetch_layer(src):
            p = f.get("properties") or {}
            kind, uses = kind_of(p.get("ALLOWED_USE"))
            tokens.update(uses or ["(not listed)"])
            seasons["none" if not season_of(p.get("SEASON_OPEN"), kind)[0] else "dates" if season_of(p.get("SEASON_OPEN"), kind)[1] else "words"] += 1
            by_state = collections.defaultdict(list)
            for line in lines_of(f.get("geometry")):
                for slug, parts in where.split(line).items():
                    by_state[slug] += parts
            if not by_state:
                outside += 1
            for slug, parts in by_state.items():
                per[slug].append({"type": "Feature", "properties": {**p, "_road": src["road"], "_src": src["id"]},
                                  "geometry": {"type": "MultiLineString", "coordinates": parts}})
    log("allowed uses: " + ", ".join(f"{k} {n:,}" for k, n in tokens.most_common()))
    log("seasons: " + ", ".join(f"{k} {n:,}" for k, n in seasons.most_common()))
    log(f"{outside:,} lines outside the 50 states and DC, or with no shape")
    for slug, feats in sorted(per.items()):
        with open(os.path.join(a.out, f"{slug}.geojson"), "w") as f:
            json.dump({"type": "FeatureCollection", "features": feats}, f)
        log(f"{slug}: {len(feats):,} lines")


# ---------------------------------------------------------------- geometry (meters, flat around each point)

M_DEG = 111195.0


def dist(a, b):
    k = math.cos(math.radians((a[1] + b[1]) / 2))
    return math.hypot((a[0] - b[0]) * k, a[1] - b[1]) * M_DEG


def heading(a, b):
    """0-180: a line has no front or back."""
    k = math.cos(math.radians(a[1]))
    return math.degrees(math.atan2((b[0] - a[0]) * k, b[1] - a[1])) % 180


def turn(a, b):
    d = abs(a - b) % 180
    return min(d, 180 - d)


def walk(line, step=STEP_M):
    """Points every [step] meters along the line, both ends included, each with the line's heading there."""
    cum = [0.0]
    for p, q in zip(line, line[1:]):
        cum.append(cum[-1] + dist(p, q))
    if cum[-1] < 1:
        return []
    n = max(1, round(cum[-1] / step))
    out, i = [], 0
    for k in range(n + 1):
        d = cum[-1] * k / n
        while i < len(line) - 2 and cum[i + 1] < d:
            i += 1
        seg = cum[i + 1] - cum[i]
        t = 0 if seg == 0 else (d - cum[i]) / seg
        p, q = line[i], line[i + 1]
        out.append((p[0] + (q[0] - p[0]) * t, p[1] + (q[1] - p[1]) * t))
    # Heading over about 20 m each way, so GPS wiggles don't matter.
    return [(p, heading(out[max(0, i - 2)], out[min(n, i + 2)])) for i, p in enumerate(out)]


def onto(p, a, b):
    """Nearest point to p on segment a-b, and its distance."""
    k = math.cos(math.radians(p[1]))
    ax, ay, bx, by = (a[0] - p[0]) * k, a[1] - p[1], (b[0] - p[0]) * k, b[1] - p[1]
    dx, dy = bx - ax, by - ay
    l2 = dx * dx + dy * dy
    t = 0 if l2 == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / l2))
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t), math.hypot(ax + dx * t, ay + dy * t) * M_DEG


def simplify(pts, tol=1.0):
    if len(pts) < 3:
        return pts
    keep, stack = {0, len(pts) - 1}, [(0, len(pts) - 1)]
    while stack:
        i, j = stack.pop()
        far, at = 0, None
        for k in range(i + 1, j):
            d = onto(pts[k], pts[i], pts[j])[1]
            if d > far:
                far, at = d, k
        if far > tol:
            keep.add(at)
            stack += [(i, at), (at, j)]
    return [pts[k] for k in sorted(keep)]


def cells_around(p, m):
    ky = m / M_DEG / CELL
    kx = ky / max(0.2, math.cos(math.radians(p[1])))
    x, y = p[0] / CELL, p[1] / CELL
    for cx in range(math.floor(x - kx), math.floor(x + kx) + 1):
        for cy in range(math.floor(y - ky), math.floor(y + ky) + 1):
            yield cx, cy


# ---------------------------------------------------------------- OpenStreetMap ways

WORDS = {"rd": "road", "tr": "trail", "trl": "trail", "dr": "drive", "ln": "lane", "ave": "avenue", "st": "street",
         "n": "north", "s": "south", "e": "east", "w": "west", "hwy": "highway", "mt": "mount", "nwr": "refuge"}
FILLER = {"the", "road", "trail", "drive", "lane", "street", "avenue", "loop", "path", "route", "of", "and", "way", "spur"}


def name_key(s):
    w = [WORDS.get(x, x) for x in re.sub(r"[^a-z0-9 ]", "", text(s).lower().replace("&", " and ")).split()]
    return frozenset(x for x in w if x not in FILLER)


class Ways:
    """The OpenStreetMap ways near the agency's lines, findable by place."""

    def __init__(self, path, near_cells):
        self.info, self.grid = [], collections.defaultdict(list)
        coarse = {(x // 50, y // 50) for x, y in near_cells}
        with open(path, encoding="utf-8") as f:
            for raw in f:
                raw = raw.strip("\x1e\n ")
                if not raw:
                    continue
                d = json.loads(raw)
                p = d.get("properties") or {}
                hw = p.get("highway")
                if not hw or hw in NOT_ROADS or d["geometry"]["type"] != "LineString":
                    continue
                pts = d["geometry"]["coordinates"]
                xs, ys = [q[0] for q in pts], [q[1] for q in pts]
                c = CELL * 50
                if not any((x, y) in coarse for x in range(math.floor(min(xs) / c), math.floor(max(xs) / c) + 1)
                           for y in range(math.floor(min(ys) / c), math.floor(max(ys) / c) + 1)):
                    continue
                self.add(pts, p, near_cells)

    def add(self, pts, p, near_cells):
        i = len(self.info)
        used = False
        for a, b in zip(pts, pts[1:]):
            h = heading(a, b)
            for x in range(math.floor(min(a[0], b[0]) / CELL), math.floor(max(a[0], b[0]) / CELL) + 1):
                for y in range(math.floor(min(a[1], b[1]) / CELL), math.floor(max(a[1], b[1]) / CELL) + 1):
                    if (x, y) in near_cells:
                        self.grid[(x, y)].append((i, a, b, h))
                        used = True
        if used:
            self.info.append({"path": p["highway"] in PATHS, "name": text(p.get("name")), "key": name_key(p.get("name")),
                              "ref": text(p.get("ref")).lower()})

    def around(self, p, h):
        """The nearest point of every way within NEAR_M that goes the same way as heading h."""
        best = {}
        for c in cells_around(p, NEAR_M):
            for i, a, b, wh in self.grid.get(c, ()):
                t = turn(h, wh)
                if t > ANGLE:
                    continue
                q, d = onto(p, a, b)
                # Past the way's end, not beside it: the agency's road goes on where this one stops.
                along = abs((q[0] - p[0]) * math.cos(math.radians(p[1])) * math.sin(math.radians(wh))
                            + (q[1] - p[1]) * math.cos(math.radians(wh))) * M_DEG
                if along > max(CLEAR_M, d * 0.35):
                    continue
                if d <= NEAR_M and (d <= MATCH_M or t <= NEAR_ANGLE) and (i not in best or d < best[i][0]):
                    best[i] = (d, q)
        return best


# ---------------------------------------------------------------- matching

def judge(p, h, ways, on_foot, key, ref):
    """("m", way, point on it), ("n", None, p) for nothing there, or ("u", way or None, nearest point)."""
    same, named, other = [], [], []
    for i, (d, q) in ways.around(p, h).items():
        w = ways.info[i]
        if (key and w["key"] == key) or (ref and w["ref"] == ref):
            named.append((d, i, q))
        if w["path"] == on_foot:
            same.append((d, i, q))
        elif d <= OTHER_KIND_M:
            other.append((d, i, q))
    if named:
        d, i, q = min(named)
        return "m", i, q
    # A path right beside the road (or a road beside the path) only counts when nothing of its own kind is close.
    if not any(c[0] <= MATCH_M for c in same):
        same = other or same
    same.sort()
    if not same:
        return "n", None, p
    d, i, q = same[0]
    if d > MATCH_M:
        return "u", None, q
    for d2, j, q2 in same[1:]:
        if d2 - d >= CLEAR_M:
            break
        if dist(q, q2) > SAME_SPOT_M:
            return "u", i, q
    return "m", i, q


def runs(marks):
    out = []
    for k, m in enumerate(marks):
        if out and out[-1][0] == m:
            out[-1][2] = k + 1
        else:
            out.append([m, k, k + 1])
    return out


def smooth(res):
    """Short blips take after their neighbors: junctions, and ends that stick out a little."""
    marks = [r[0] for r in res]
    if len(marks) < 8:
        # A very short line is one thing or another.
        top = collections.Counter(marks).most_common(1)[0][0]
        if top == "m" and any(r[1] is None for r in res):
            return marks
        return [top] * len(marks)
    for limit, mark in ((6, "u"), (3, "m"), (3, "n")):
        rs = runs(marks)
        for k, (m, a, b) in enumerate(rs):
            if m != mark or b - a >= limit or len(rs) == 1:
                continue
            sides = {rs[j][0] for j in (k - 1, k + 1) if 0 <= j < len(rs)}
            if len(sides) != 1:
                continue
            to = sides.pop()
            # Matched points need a way to sit on.
            if to == "m" and any(res[x][1] is None for x in range(a, b)):
                to = "drop" if m == "n" else m
            for x in range(a, b):
                marks[x] = to
    return marks


class Seen:
    """Points already on the map, to leave out lines the agency lists twice."""

    def __init__(self):
        self.grid = collections.defaultdict(list)

    def has(self, p, h):
        return any(turn(h, h2) <= ANGLE and dist(p, q) <= REPEAT_M
                   for c in cells_around(p, REPEAT_M) for q, h2 in self.grid.get(c, ()))

    def add(self, pts):
        for p, h in pts:
            self.grid[(math.floor(p[0] / CELL), math.floor(p[1] / CELL))].append((p, h))


def match_line(line, ways, seen, on_foot, key, ref, stats):
    """The pieces to draw, [{"m": 0/1, "label": 0/1, "pts": [...]}], and the unclear parts for review."""
    samples = walk(line)
    if not samples:
        return [], [], []
    res = [judge(p, h, ways, on_foot, key, ref) for p, h in samples]
    marks = smooth(res)
    spots = [res[k][2] if marks[k] == "m" else samples[k][0] for k in range(len(samples))]
    # Repeats: judged on where the line would be drawn.
    rep = [marks[k] in "mn" and seen.has(spots[k], samples[k][1]) for k in range(len(samples))]
    for on, a, b in runs(rep):
        if on and (b - a >= 4 or b - a == len(rep)):
            for k in range(a, b):
                marks[k] = "r"
    step = sum(dist(samples[k][0], samples[k + 1][0]) for k in range(len(samples) - 1)) / (len(samples) - 1)
    pieces, review, drawn = [], [], []
    for m, a, b in runs(marks):
        stats[m] += (b - a) * step
        if m == "u":
            review.append([p for p, _ in samples[max(0, a - 1):b + 1]])
        if m not in ("m", "n"):
            continue
        drawn += [(spots[k], samples[k][1]) for k in range(a, b)]
        pts = [spots[k] for k in range(a, b)]
        if m == "n":
            # Meet the neighbors, so there's no gap where the kind of piece changes.
            if a > 0 and marks[a - 1] in ("m", "r"):
                pts.insert(0, spots[a - 1])
            if b < len(marks) and marks[b] in ("m", "r"):
                pts.append(spots[b])
        named = m == "m" and sum(1 for k in range(a, b) if ways.info[res[k][1]]["name"]) * 2 > b - a
        # A jump means the match moved to another way: start a new piece rather than cut across.
        cur = pts[:1]
        parts = []
        for p, q in zip(pts, pts[1:]):
            if m == "m" and dist(p, q) > 4 * STEP_M:
                parts.append(cur)
                cur = []
            cur.append(q)
        parts.append(cur)
        pieces += [{"m": int(m == "m"), "label": int(not named), "pts": simplify(c)} for c in parts if len(c) >= 2]
    return pieces, review, drawn


ORDER = {"truck": 0, "atv": 1, "unknown": 2, "foot": 3}


def cmd_match(a):
    feats = json.load(open(a.agency))["features"]
    todo, near = [], set()
    stats = collections.Counter()
    for f in feats:
        p = f["properties"]
        kind, uses = kind_of(p.get("ALLOWED_USE"))
        if kind == "water" or text(p.get("SHARED_SYSTEM")).lower() == "water trail":
            stats["water trails skipped"] += 1
            continue
        lines = [ln for ln in f["geometry"]["coordinates"] if len(ln) >= 2]
        todo.append((ORDER[kind], text(p.get("FEATURE_ID")) or text(p.get("GlobalID")) or f"{p['_src']}-{p.get('OBJECTID')}", kind, uses, p, lines))
        for ln in lines:
            for q, _ in walk(ln, 40.0) or []:
                near.update(cells_around(q, NEAR_M + 40))
    todo.sort(key=lambda t: t[:2])
    ways = Ways(a.osm, near)
    log(f"{len(todo):,} agency lines, {len(ways.info):,} OpenStreetMap ways near them")

    seen, trails, review, meters = Seen(), [], [], collections.Counter()
    for _, fid, kind, uses, p, lines in todo:
        name = text(p.get("FEATURE_NAME")) or text(p.get("MAP_LABEL"))
        # A plain number is only a road number to OpenStreetMap when it comes with a name to back it up,
        # so numbers count only with letters in them.
        no = text(p.get("ROUTE_NO"))
        ref = no.lower() if re.search(r"[a-z]", no, re.I) else ""
        on_foot = kind == "foot" or (kind == "unknown" and not p["_road"])
        pieces, drawn = [], []
        for ln in lines:
            got, unclear, pts = match_line(ln, ways, seen, on_foot, name_key(name), ref, meters)
            pieces += got
            drawn += pts
            review += [{"type": "Feature", "properties": {"name": name, "unit": text(p.get("AGENCY_UNIT")), "id": fid, "kind": kind},
                        "geometry": {"type": "LineString", "coordinates": [[round(x, 5), round(y, 5)] for x, y in u]}}
                       for u in unclear if len(u) >= 2]
        seen.add(drawn)
        if not pieces:
            continue
        season, dates = season_of(p.get("SEASON_OPEN"), kind)
        t = {"id": fid, "name": name, "no": no, "kind": kind, "uses": uses, "season": season,
             "open": dates, "note": text(p.get("SPECIAL_USE_DESCRIPTION")), "surface": text(p.get("SURFACE_TYPE")),
             "unit": re.sub(r"^USFWS:\s*", "", text(p.get("AGENCY_UNIT"))), "agency": text(p.get("ORIGIN_AGENCY")),
             "date": text(p.get("PUBLISHED_DATE"))[:10],
             "lines": [{"m": c["m"], "label": c["label"], "pts": [[round(x, 5), round(y, 5)] for x, y in c["pts"]]} for c in pieces]}
        trails.append({k: v for k, v in t.items() if v not in ("", None, [])})
        stats[kind] += 1

    doc = {"format": 1, "source": "MAPLand Act layers: U.S. Fish and Wildlife Service (US government work); matched lines © OpenStreetMap contributors (ODbL)",
           "trails": trails}
    # No build time inside (and none in the gzip header), so an unchanged month gives the same file.
    with open(a.out, "wb") as f, gzip.GzipFile(fileobj=f, mode="wb", mtime=0, filename="") as z:
        z.write(json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode())
    if a.review:
        with open(a.review, "w") as f:
            json.dump({"type": "FeatureCollection", "features": review}, f, separators=(",", ":"))
    mi = {k: v / 1609.344 for k, v in meters.items()}
    log(f"drawn: {len(trails):,} ({', '.join(f'{k} {v:,}' for k, v in stats.items())}), {os.path.getsize(a.out):,} bytes")
    log(f"miles: {mi.get('m', 0):.1f} matched to OpenStreetMap, {mi.get('n', 0):.1f} added, "
        f"{mi.get('u', 0):.1f} unclear (review list, {len(review):,} parts), {mi.get('r', 0):.1f} listed twice, {mi.get('drop', 0):.1f} stubs dropped")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("--out", required=True)
    f.add_argument("--work", default="work")
    f.add_argument("--states-file", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "states.json"))
    m = sub.add_parser("match")
    m.add_argument("--agency", required=True)
    m.add_argument("--osm", required=True)
    m.add_argument("--out", required=True)
    m.add_argument("--review")
    a = ap.parse_args()
    (cmd_fetch if a.cmd == "fetch" else cmd_match)(a)


if __name__ == "__main__":
    main()
