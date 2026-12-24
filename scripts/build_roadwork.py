#!/usr/bin/env python3
"""Builds the live work zone and road closure files the app downloads (one per state).

Source: the Work Zone Data Exchange (WZDx) feeds that state DOTs, toll roads and cities publish in
one shared format, listed in USDOT's WZDx Feed Registry (data.transportation.gov dataset 69qe-yiui).
Each feed is a GeoJSON FeatureCollection of road events: work zones, detours and restrictions,
with the road, direction, lane closures, reduced speed and start/end times. Versions 3.x, 4.x and
the newer Connected Work Zone (CWZ 1.0) feeds are read the same way; unknown fields are ignored.

Feeds come from the registry each run (feeds join and leave often), used exactly as listed there.
Some registry links carry the DOT's public key; feeds that need a key we don't have just fail and
show up in the status file. Secret WZDX_FEED_URLS (JSON {"feedname": "full url"}) overrides or adds
feeds, e.g. a SmarterRoads link with a personal token. A copy of the last registry is kept in the
work folder and used when the registry itself is down.

Also reads closures, crashes and road work from the state 511 sites on the shared Iteris 511
platform (Utah, Nevada, Arizona, Alaska, Connecticut, New York and a few more; see roadwork_511.py),
one free key per state, kept in the same secret as "511-<state>": "KEY". Their road work and
closures are dropped where a WZDx feed already shows an event at the same spot.

California's lane and road closures come from the Caltrans Lane Closure System, one file per
district, no key (roadwork_caltrans.py); same same-spot rule as the 511 sites. Maryland, Maine and
Louisiana closures (and Louisiana's crashes) come from their public map services, no key
(roadwork_arcgis.py). Nebraska's crashes, closures and road work come from its CARS hub (FEU-g XML),
with the login in secret CARS_NE_LOGIN ("username:password"; roadwork_cars.py).

Each event goes into the state whose outline (US Census cartographic boundary file) holds its first
point. Events already over, or starting more than LOOKAHEAD_DAYS out, are dropped. Two feeds that
publish the same work zone (Florida has two) keep one copy.

Output (in --out):
  roadwork-<slug>.json.gz   {"format":1,"events":[...]} sorted by id; same events -> same bytes
  roadwork-index.json       generated time, per-state count + sha256, per-feed status
Event fields (short keys keep phone files small):
  id   stable id (feed name + the feed's id)
  t    "work-zone" | "restriction" | "closure" | "incident"   (the last two only from 511 sites;
       WZDx "detour" events, the detour routes, are left out)
  imp  vehicle impact: "closed", "some-closed", "alternating", "shift", "open", "unknown"
  rd   road names joined with " / "     dir  "n","s","e","w","b" (both),"in","out" or ""
  lc   lanes closed (count, when the feed lists lanes)   side  "left" | "right" | "" (merge side)
  v    reduced speed limit, mph (rounded to 5), 0 = none given
  s,e  start / end, epoch seconds (e = 0: no end given)
  wk   1 when workers are present        from,to  cross streets         x  short description
  src  feed's organization                g  [[lat, lon], ...] simplified line (5 decimals)

Usage:
  build_roadwork.py --out out/ [--work work/] [--states virginia,maryland]
  build_roadwork.py --out out/ --feeds-file my-feeds.json      (local test: [{feedname,url,...}])
  build_roadwork.py --out out/ --geojson a.geojson,b.geojson  (local test: read files, no network)
  build_roadwork.py --out out/ --geojson a.geojson --events511 utah=ut.json   (local test, 511 list)
Python standard library only.
"""
import argparse
import concurrent.futures
import gzip
import hashlib
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from build_cell_sites import bbox, census_outlines, inside  # noqa: E402
import roadwork_511  # noqa: E402
import roadwork_arcgis  # noqa: E402
import roadwork_caltrans  # noqa: E402
import roadwork_cars  # noqa: E402
import roadwork_vdot  # noqa: E402

REGISTRY_URLS = [
    "https://data.transportation.gov/resource/69qe-yiui.json?$limit=1000",
    "https://data.transportation.gov/api/views/69qe-yiui/rows.json?accessType=DOWNLOAD",  # gone (410) since 2026-12
]
UA = "TruckAlertsMaps/1.0 (work zone alerts; github.com/WheelMonk/truck-alerts-maps)"
LOOKAHEAD_DAYS = 7
SIMPLIFY_M = 15.0
MAX_POINTS = 120
MAX_TEXT = 160
FEED_TIMEOUT_S = 90
SUPPORTED_VERSION = re.compile(r"^(3|4|cwz)", re.I)

IMPACT = {
    "all-lanes-closed": "closed",
    "some-lanes-closed": "some-closed",
    "some-lanes-closed-merge-left": "some-closed",
    "some-lanes-closed-merge-right": "some-closed",
    "some-lanes-closed-split": "some-closed",
    "alternating-one-way": "alternating",
    "flagging": "alternating",
    "temporary-traffic-signal": "alternating",
    "all-lanes-open-shift-left": "shift",
    "all-lanes-open-shift-right": "shift",
    "all-lanes-open-split": "shift",
    "all-lanes-open": "open",
    "unknown": "unknown",
}
DIRS = {
    "northbound": "n", "southbound": "s", "eastbound": "e", "westbound": "w",
    "both": "b", "inner-loop": "in", "outer-loop": "out", "undefined": "", "unknown": "",
}
# "detour" events are the detour routes themselves (open roads traffic is sent onto), so they're left out.
EVENT_TYPES = {"work-zone": "work-zone", "restriction": "restriction"}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def get(url, timeout=FEED_TIMEOUT_S, tries=2, headers=None):
    last = None
    for i in range(tries):
        try:
            h = {"User-Agent": UA, "Accept": "application/json, application/geo+json, */*"}
            h.update(headers or {})
            req = urllib.request.Request(url, headers=h)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = r.read()
            if data[:2] == b"\x1f\x8b":
                data = gzip.decompress(data)
            return data
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}"
            if e.code in (400, 401, 403, 404):
                break
        except Exception as e:  # noqa: BLE001 - network hiccups: retry once
            last = f"{type(e).__name__}: {e}"
        time.sleep(5 * (i + 1))
    raise RuntimeError(last)


# --- registry ---------------------------------------------------------------------------------

def parse_registry(data):
    """Registry download (Socrata rows.json or resource JSON) -> list of feed dicts."""
    doc = json.loads(data)
    if isinstance(doc, dict) and "meta" in doc:  # rows.json: columns in meta, values in data
        cols = [c.get("fieldName", "") for c in doc["meta"]["view"]["columns"]]
        rows = [dict(zip(cols, r)) for r in doc["data"]]
    else:
        rows = doc
    feeds = []
    for r in rows:
        url = r.get("url")
        if isinstance(url, dict):
            url = url.get("url")
        if isinstance(url, list):
            url = url[0]
        if not url:
            continue
        feeds.append({
            "feedname": str(r.get("feedname") or "").strip(),
            "state": str(r.get("state") or "").strip(),
            "org": str(r.get("issuingorganization") or "").strip(),
            "url": str(url).strip(),
            "version": str(r.get("version") or "").strip(),
            "active": str(r.get("active")).lower() in ("true", "1", "yes"),
            "needapikey": str(r.get("needapikey")).lower() in ("true", "1", "yes"),
        })
    return feeds


def load_registry(work):
    cache = os.path.join(work, "registry.json")
    for url in REGISTRY_URLS:
        try:
            feeds = parse_registry(get(url, timeout=120, tries=3))
            if feeds:
                with open(cache, "w") as f:
                    json.dump(feeds, f)
                return feeds
        except Exception as e:  # noqa: BLE001
            log(f"registry {url}: {e}")
    if os.path.exists(cache):
        log("registry down; using the last saved copy")
        return json.load(open(cache))
    sys.exit("WZDx registry unreachable and no saved copy")


def smarterroads_url(url, registry_url):
    """A VDOT SmarterRoads portal link (smarterroads.vdot.virginia.gov/dataset/detail?...&tokenStringParam=T)
    opens the website, not the data. The data is on the gateway the registry lists, with token=T."""
    q = urllib.parse.urlsplit(url)
    if "smarterroads" not in q.netloc or "tokenStringParam" not in q.query:
        return url
    token = urllib.parse.parse_qs(q.query).get("tokenStringParam", [""])[0]
    base = registry_url or "https://data.511-atis-ttrip-prod.iteriscloud.com/smarterRoads/workzone/workZoneJSON/current/workZone.json"
    b = urllib.parse.urlsplit(base)
    params = [(k, v) for k, v in urllib.parse.parse_qsl(b.query) if k not in ("token", "tokenStringParam")] + [("token", token)]
    return urllib.parse.urlunsplit((b.scheme, b.netloc, b.path, urllib.parse.urlencode(params), ""))


def parse_overrides(text, max_fixes=30):
    """The secret's JSON, forgiving the usual hand-editing slips: a missing comma between entries, a
    comma before the closing brace, curly quotes from a word processor. Returns (dict, fixes)."""
    fixes = 0
    for a, b in (("\u201c", '"'), ("\u201d", '"'), ("\u2018", "'"), ("\u2019", "'")):
        if a in text:
            text, fixes = text.replace(a, b), fixes + 1
    while True:
        try:
            doc = json.loads(text)
            if not isinstance(doc, dict):
                raise ValueError("not a {...} object")
            return doc, fixes
        except json.JSONDecodeError as e:
            if fixes >= max_fixes:
                raise
            if e.msg.startswith("Expecting ',' delimiter"):
                text = text[:e.pos] + "," + text[e.pos:]  # the parser stopped right where the comma belongs
            elif e.msg.startswith("Illegal trailing comma") and text[e.pos:e.pos + 1] == ",":
                text = text[:e.pos] + text[e.pos + 1:]  # Python 3.13+ points at the comma itself
            elif e.msg.startswith("Expecting property name") and text[:e.pos].rstrip().endswith(","):
                cut = len(text[:e.pos].rstrip()) - 1  # trailing comma before }
                text = text[:cut] + text[cut + 1:]
            else:
                raise
            fixes += 1


def apply_overrides(feeds, overrides):
    """WZDX_FEED_URLS secret: {"feedname": "url"} replaces that feed's url or adds a feed.
    A feed whose key goes in a header instead: {"feedname": {"url": "...", "headers": {"Name": "key"}}}."""
    by_name = {f["feedname"]: f for f in feeds}
    for name, url in overrides.items():
        headers = None
        if isinstance(url, dict):
            url, headers = url.get("url", ""), url.get("headers") or {}
            if not url and name in by_name:
                url = by_name[name]["url"]
        url = url.strip().replace("&amp;", "&")  # links copied from a web page sometimes keep the HTML escape
        url = smarterroads_url(url, by_name.get(name, {}).get("url", ""))
        if name in by_name:
            by_name[name]["url"] = url
            by_name[name]["active"] = True
            if headers:
                by_name[name]["headers"] = headers
        else:
            feeds.append({"feedname": name, "state": "", "org": name, "url": url, "version": "4", "active": True,
                          "needapikey": False, "headers": headers or {}})
    return feeds


# --- reading events ---------------------------------------------------------------------------

def parse_time(v):
    if not v:
        return 0
    if isinstance(v, (int, float)):
        return int(v / 1000 if v > 1e11 else v)
    s = str(v).strip().replace("Z", "+00:00")
    if re.match(r".*[+-]\d{4}$", s):
        s = s[:-2] + ":" + s[-2:]
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        try:
            d = datetime.fromisoformat(s[:19])
        except ValueError:
            return 0
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return int(d.timestamp())


def mph(props):
    kph = props.get("reduced_speed_limit_kph")
    if kph is None and props.get("reduced_speed_limit") is not None:
        v = props.get("reduced_speed_limit")  # v3: mph
        try:
            return int(round(float(v) / 5) * 5)
        except (TypeError, ValueError):
            return 0
    try:
        return int(round(float(kph) / 1.609344 / 5) * 5) if kph else 0
    except (TypeError, ValueError):
        return 0


def lanes_closed(props):
    lanes = props.get("lanes") or []
    closed, side = 0, ""
    if not isinstance(lanes, list):
        return 0, ""
    ordered = sorted((l for l in lanes if isinstance(l, dict)), key=lambda l: l.get("order") or 0)
    travel = [l for l in ordered if (l.get("type") or "general") in ("general", "exit-lane", "entrance-lane", "hov", "reversible", "express", "turn-only", "center-left-turn-lane", "two-way-center-turn-lane")]
    for i, l in enumerate(travel):
        if str(l.get("status", "")).lower() == "closed":
            closed += 1
            # order counts from the left (WZDx), so closures in the left half merge right, and the reverse.
            side = "left" if i < len(travel) / 2 else "right"
    return closed, side


def coords(geom):
    """GeoJSON geometry -> list of (lat, lon)."""
    if not isinstance(geom, dict):
        return []
    t, c = geom.get("type"), geom.get("coordinates")
    try:
        if t == "Point":
            return [(c[1], c[0])]
        if t in ("LineString", "MultiPoint"):
            return [(p[1], p[0]) for p in c]
        if t == "MultiLineString":
            return [(p[1], p[0]) for line in c for p in line]
        if t == "Polygon":
            return [(p[1], p[0]) for p in c[0]]
    except (TypeError, IndexError):
        return []
    return []


def simplify(pts, tol_m=SIMPLIFY_M, max_points=MAX_POINTS):
    """Douglas-Peucker in local metres; then thinned evenly if still too long."""
    if len(pts) <= 2:
        return pts
    lat0 = math.radians(pts[0][0])
    xy = [(p[1] * 111320 * math.cos(lat0), p[0] * 110540) for p in pts]

    def seg_dist(p, a, b):
        dx, dy = b[0] - a[0], b[1] - a[1]
        if dx == dy == 0:
            return math.hypot(p[0] - a[0], p[1] - a[1])
        t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / (dx * dx + dy * dy)))
        return math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy)

    keep = {0, len(pts) - 1}
    stack = [(0, len(pts) - 1)]
    while stack:
        i, j = stack.pop()
        best, k = 0.0, -1
        for m in range(i + 1, j):
            d = seg_dist(xy[m], xy[i], xy[j])
            if d > best:
                best, k = d, m
        if best > tol_m:
            keep.add(k)
            stack += [(i, k), (k, j)]
    out = [pts[i] for i in sorted(keep)]
    if len(out) > max_points:
        step = (len(out) - 1) / (max_points - 1)
        out = [out[round(i * step)] for i in range(max_points)]
    return out


def clean_text(s):
    s = re.sub(r"<[^>]+>", " ", str(s or ""))
    s = re.sub(r"\s+", " ", s).strip()
    return s[:MAX_TEXT - 1] + "…" if len(s) > MAX_TEXT else s


def read_feed(doc, feed, now):
    """One feed's JSON -> list of compact events (dropping ones already over or far off)."""
    feats = doc.get("features") if isinstance(doc, dict) else None
    if not isinstance(feats, list):
        raise ValueError("no features list")
    out = []
    for f in feats:
        if not isinstance(f, dict):
            continue
        p = f.get("properties") or {}
        core = p.get("core_details") or p  # v4 / CWZ nest common fields; v3 keeps them flat
        etype = str(core.get("event_type") or p.get("event_type") or "work-zone").lower()
        if etype not in EVENT_TYPES:
            continue
        g = simplify(coords(f.get("geometry")))
        if not g:
            continue
        s = parse_time(p.get("start_date") or p.get("start_date_time"))
        e = parse_time(p.get("end_date") or p.get("end_date_time"))
        if e and e < now - 3600:
            continue
        if s and s > now + LOOKAHEAD_DAYS * 86400:
            continue
        roads = core.get("road_names") or ([core["road_name"]] if core.get("road_name") else [])
        if isinstance(roads, str):
            roads = [roads]
        imp_raw = str(p.get("vehicle_impact") or "unknown").lower()
        lc, side = lanes_closed(p)
        if "merge-left" in imp_raw:
            side = "right"
        elif "merge-right" in imp_raw:
            side = "left"
        fid = str(f.get("id") or core.get("road_event_id") or p.get("road_event_id") or hashlib.sha1(json.dumps(g).encode()).hexdigest()[:12])
        workers = p.get("worker_presence") or {}
        wk = p.get("workers_present")
        if isinstance(workers, dict) and workers.get("are_workers_present") is not None:
            wk = workers.get("are_workers_present")
        ev = {
            "id": f"{feed['feedname']}:{fid}"[:80],
            "t": EVENT_TYPES[etype],
            "imp": IMPACT.get(imp_raw, "unknown"),
            "rd": " / ".join(str(r).strip() for r in roads if str(r).strip())[:80],
            "dir": DIRS.get(str(core.get("direction") or "").lower(), ""),
            "lc": lc,
            "side": side,
            "v": mph(p),
            "s": s,
            "e": e,
            "wk": 1 if wk is True else 0,
            "from": clean_text(p.get("beginning_cross_street"))[:60],
            "to": clean_text(p.get("ending_cross_street"))[:60],
            "x": clean_text(core.get("description") or p.get("description")),
            "src": feed.get("org") or feed["feedname"],
            "g": [[round(a, 5), round(b, 5)] for a, b in g],
        }
        out.append(ev)
    return out


def fetch_feed(feed, now):
    t0 = time.time()
    data = get(feed["url"], headers=feed.get("headers"))
    try:
        doc = json.loads(data)
    except ValueError:
        # Usually an HTML sign-in or error page: show its start (never the URL, which can hold a key).
        head = re.sub(r"\s+", " ", data[:300].decode("utf-8", "replace"))
        raise ValueError(f"not JSON ({len(data):,} bytes): {head[:160]}")
    events = read_feed(doc, feed, now)
    return events, round(time.time() - t0, 1)


def dedupe(events):
    """Same road event from two feeds: keep a full closure first, then WZDx over 511, then more detail."""
    best = {}
    for ev in events:
        a, b = ev["g"][0], ev["g"][-1]
        key = (round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), ev["dir"], ev["s"] // 3600)
        old = best.get(key)
        rank = lambda e: (e["imp"] == "closed", not e.get("_extra"), len(e["g"]), bool(e["lc"]), bool(e["x"]))  # noqa: E731
        if old is None or rank(ev) > rank(old):
            best[key] = ev
    return list(best.values())


def near_wzdx(events):
    """Drops 511 road work and closures that a WZDx feed already shows at the same spot (within about
    200 m), keeping a 511 full closure where the WZDx event there isn't one. Crashes are always kept."""
    cell = 0.002  # degrees, about 200 m north-south

    def cells(g, step_m=100):
        out = set()
        for (a, b), (c, d) in zip(g, g[1:] or g):
            n = max(1, int(math.hypot((c - a) * 110540, (d - b) * 111320 * math.cos(math.radians(a))) // step_m))
            for i in range(n + 1):
                out.add((int((a + (c - a) * i / n) // cell), int((b + (d - b) * i / n) // cell)))
        return out

    wz_any, wz_closed = set(), set()
    for ev in events:
        if ev.get("_extra"):
            continue
        c = cells(ev["g"])
        wz_any |= c
        if ev["imp"] == "closed":
            wz_closed |= c
    keep, dropped = [], 0
    for ev in events:
        if ev.get("_extra") and ev["t"] in ("work-zone", "closure"):
            grid = wz_closed if ev["imp"] == "closed" else wz_any
            ends = [ev["g"][0], ev["g"][-1], ev["g"][len(ev["g"]) // 2]]
            if any((int(la // cell) + dy, int(lo // cell) + dx) in grid for la, lo in ends for dy in (-1, 0, 1) for dx in (-1, 0, 1)):
                dropped += 1
                continue
        keep.append(ev)
    return keep, dropped


def fetch_511(feed, now):
    return roadwork_511.fetch(feed, now, get, simplify=simplify, clean_text=clean_text, iso_time=parse_time,
                              lookahead_days=LOOKAHEAD_DAYS)


def fetch_caltrans(feed, now):
    return roadwork_caltrans.fetch(feed, now, get, simplify=simplify, clean_text=clean_text, lookahead_days=LOOKAHEAD_DAYS)


def fetch_arcgis(feed, now):
    return roadwork_arcgis.fetch(feed, now, get, simplify=simplify, clean_text=clean_text, lookahead_days=LOOKAHEAD_DAYS)


def fetch_cars(feed, now):
    return roadwork_cars.fetch(feed, now, get, simplify=simplify, clean_text=clean_text, lookahead_days=LOOKAHEAD_DAYS)


def fetch_vdot(feed, now):
    return roadwork_vdot.fetch(feed, now, get, simplify=simplify, clean_text=clean_text, iso_time=parse_time,
                               lookahead_days=LOOKAHEAD_DAYS)


def fetch_vdot_closures(feed, now):
    return roadwork_vdot.fetch_closures(feed, now, get, simplify=simplify, clean_text=clean_text, iso_time=parse_time,
                                        lookahead_days=LOOKAHEAD_DAYS)


def gz(obj):
    return gzip.compress(json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode(), 9, mtime=0)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True)
    ap.add_argument("--work", default="work")
    ap.add_argument("--states", default="all")
    ap.add_argument("--states-file", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "states.json"))
    ap.add_argument("--feeds-file", help="local feed list instead of the registry")
    ap.add_argument("--geojson", help="comma-separated local feed files (test; no network for feeds)")
    ap.add_argument("--arcgis", help="comma-separated feedname=lines.geojson map service answers (test; no network)")
    ap.add_argument("--cars", help="comma-separated state=feu-g.xml CARS hub files (test; no network)")
    ap.add_argument("--vdot", help="VDOT SmarterRoads incident TMDD XML file (test; no network)")
    ap.add_argument("--caltrans", help="comma-separated Caltrans LCS district files (test; no network)")
    ap.add_argument("--events511", help="comma-separated state=file.json 511 event lists (test; no network)")
    ap.add_argument("--outlines", help="JSON {state name: rings} instead of the Census download (tests)")
    ap.add_argument("--now", type=int, default=0, help="pretend time, epoch seconds (tests)")
    a = ap.parse_args()
    now = a.now or int(time.time())
    os.makedirs(a.out, exist_ok=True)
    os.makedirs(a.work, exist_ok=True)

    states = json.load(open(a.states_file))["states"]
    if a.states != "all":
        want = {s.strip() for s in a.states.split(",") if s.strip()}
        states = [s for s in states if s["slug"] in want]

    statuses, events = [], []
    if a.geojson or a.caltrans or a.events511 or a.arcgis or a.cars or a.vdot:
        for path in filter(None, (a.geojson or "").split(",")):
            feed = {"feedname": os.path.basename(path).split(".")[0], "org": "test", "url": path}
            evs = read_feed(json.load(open(path)), feed, now)
            statuses.append({"feed": feed["feedname"], "ok": True, "events": len(evs)})
            events += evs
        for path in (a.caltrans or "").split(","):
            if not path:
                continue
            feed = dict(roadwork_caltrans.feeds()[0], feedname="caltrans-test")
            evs = roadwork_caltrans.read_events(json.load(open(path, encoding="utf-8-sig")), feed, now, simplify, clean_text, LOOKAHEAD_DAYS)
            for ev in evs:
                ev["_extra"] = True
            statuses.append({"feed": feed["feedname"], "state": "california", "ok": True, "events": len(evs)})
            events += evs
        for item in filter(None, (a.cars or "").split(",")):
            slug, path = item.split("=", 1)
            st, base, org = roadwork_cars.HUBS[slug]
            feed = {"feedname": f"cars-{st.lower()}", "state": slug, "org": org}
            evs = roadwork_cars.read_events(open(path, "rb").read(), feed, now, simplify, clean_text, LOOKAHEAD_DAYS)
            for ev in evs:
                ev["_extra"] = True
            statuses.append({"feed": feed["feedname"], "state": slug, "ok": True, "events": len(evs)})
            events += evs
        if a.vdot:
            feed = {"feedname": roadwork_vdot.NAME, "state": "virginia", "org": roadwork_vdot.ORG}
            evs = roadwork_vdot.read_events(open(a.vdot, "rb").read(), feed, now, simplify, clean_text, parse_time, LOOKAHEAD_DAYS)
            for ev in evs:
                ev["_extra"] = True
            statuses.append({"feed": feed["feedname"], "state": "virginia", "ok": True, "events": len(evs)})
            events += evs
        for item in filter(None, (a.arcgis or "").split(",")):
            name, path = item.split("=", 1)
            src = next(f for f in roadwork_arcgis.feeds() if f["feedname"] == name)
            evs = roadwork_arcgis.read(src, {"lines": json.load(open(path))["features"]}, now, simplify, clean_text, LOOKAHEAD_DAYS)
            for ev in evs:
                ev["_extra"] = True
            statuses.append({"feed": name, "state": src["state"], "ok": True, "events": len(evs)})
            events += evs
        for item in (a.events511 or "").split(","):
            if not item:
                continue
            slug, path = item.split("=", 1)
            feed = roadwork_511.split_overrides({"511-" + slug: "test"})[0][0]
            evs = roadwork_511.read_events(json.load(open(path)), feed, now, simplify, clean_text, parse_time, LOOKAHEAD_DAYS)
            for ev in evs:
                ev["_extra"] = True
            statuses.append({"feed": feed["feedname"], "state": slug, "ok": True, "events": len(evs)})
            events += evs
    else:
        feeds = json.load(open(a.feeds_file)) if a.feeds_file else load_registry(a.work)
        feeds511, vdot_token = [], {}
        overrides = os.environ.get("WZDX_FEED_URLS", "").strip()
        if overrides:
            try:
                parsed, fixes = parse_overrides(overrides)
                if fixes:
                    log(f"WZDX_FEED_URLS: fixed {fixes} small JSON mistake(s) (missing or extra comma, curly quotes). Worth correcting in the secret.")
            except ValueError as e:
                # Never print the secret itself: it holds keys. Say where it breaks so it can be fixed.
                log(f"WZDX_FEED_URLS isn't valid JSON ({str(e).split(':')[0]}; at character {getattr(e, 'pos', '?')}). Using the registry links only.")
                parsed = {}
            vdot_token, parsed = roadwork_vdot.split_overrides(parsed)
            feeds511, parsed, unknown = roadwork_511.split_overrides(parsed)
            for name in unknown:
                log(f"{name}: no 511 site known for that state (known: {', '.join(roadwork_511.SITES)})")
            feeds = apply_overrides(feeds, parsed)
        feeds = [f for f in feeds if f.get("active", True) and f.get("url")]
        cars = roadwork_cars.feeds()
        extra = feeds511 + roadwork_caltrans.feeds() + roadwork_arcgis.feeds() + cars + roadwork_vdot.feeds(vdot_token, feeds)
        log(f"{len(feeds)} active feeds, {len(feeds511)} 511 sites, 12 Caltrans districts, {len(roadwork_arcgis.SOURCES)} state map services, {len(cars)} CARS hubs")
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
            futs = {pool.submit(fetch_feed, f, now): f for f in feeds}
            fetchers = {"511": fetch_511, "caltrans": fetch_caltrans, "arcgis": fetch_arcgis, "cars": fetch_cars, "vdot": fetch_vdot, "vdotclosures": fetch_vdot_closures}
            futs.update({pool.submit(fetchers[f["kind"]], f, now): f for f in extra})
            for fut in concurrent.futures.as_completed(futs):
                f = futs[fut]
                st = {"feed": f["feedname"], "state": f.get("state", ""), "org": f.get("org", ""), "version": f.get("version", "")}
                if not f.get("kind") and not SUPPORTED_VERSION.match(st["version"] or "4"):
                    st["note"] = "old format, read as v3"
                try:
                    evs, secs = fut.result()
                    if f.get("kind"):
                        for ev in evs:
                            ev["_extra"] = True
                    st.update(ok=True, events=len(evs), seconds=secs)
                    events += evs
                except Exception as e:  # noqa: BLE001 - one bad feed never stops the rest
                    st.update(ok=False, events=0, error=str(e)[:200])
                statuses.append(st)
                log(f"  {st['feed']:<22} {'ok ' if st['ok'] else 'ERR'} {st.get('events', 0):>6} {st.get('error', '')}")
    before = len(events)
    events = dedupe(events)
    log(f"{before:,} events, {len(events):,} after removing duplicates")
    events, same_spot = near_wzdx(events)
    if same_spot:
        log(f"{same_spot:,} 511 / Caltrans / map service road work and closure events left out: a WZDx feed shows the same spot")
    for ev in events:
        ev.pop("_extra", None)

    outlines = json.load(open(a.outlines)) if a.outlines else census_outlines(a.work)
    boxes = {}
    for s in states:
        rings = outlines.get(s["name"])
        if rings:
            boxes[s["slug"]] = (bbox(rings), rings)

    per_state = {s["slug"]: [] for s in states}
    unplaced = 0
    for ev in events:
        lat, lon = ev["g"][0]
        slug = next((k for k, ((x0, y0, x1, y1), rings) in boxes.items()
                     if x0 <= lon <= x1 and y0 <= lat <= y1 and inside(rings, lon, lat)), None)
        if slug is None:
            unplaced += 1  # Canada (Quebec feed), or just offshore
            continue
        per_state[slug].append(ev)

    index = {"format": 1, "generated": now, "source": "USDOT WZDx Feed Registry and the state/local feeds it lists; state 511 sites",
             "unplaced": unplaced, "states": {}, "feeds": sorted(statuses, key=lambda s: s["feed"])}
    for slug, evs in per_state.items():
        evs.sort(key=lambda e: e["id"])
        body = gz({"format": 1, "events": evs})
        with open(os.path.join(a.out, f"roadwork-{slug}.json.gz"), "wb") as f:
            f.write(body)
        index["states"][slug] = {"events": len(evs), "closed": sum(1 for e in evs if e["imp"] == "closed"),
                                 "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}
    with open(os.path.join(a.out, "roadwork-index.json"), "w") as f:
        json.dump(index, f, indent=1)
    have = sorted((v["events"], k) for k, v in index["states"].items() if v["events"])
    log(f"{len(have)} states with events; outside every state: {unplaced}")
    for n, k in reversed(have):
        log(f"  {k:<16} {n:>6}  ({index['states'][k]['closed']} fully closed, {index['states'][k]['bytes']:,} bytes)")
    ok = sum(1 for s in statuses if s["ok"])
    log(f"feeds: {ok} ok, {len(statuses) - ok} failed")


if __name__ == "__main__":
    main()
