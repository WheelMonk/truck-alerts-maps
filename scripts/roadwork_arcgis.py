"""Reads road closures that state DOTs publish as public ArcGIS map services (no key, no account),
for build_roadwork.py.

  Maryland  SHA road closures (mostly local roads closed for work, crashes, flooding, events)
            geodata.md.gov .../SHA_RoadClosure/RoadClosureActive/MapServer  1 = lines, 0 = points
  Maine     MaineDOT active road closures (Waze-style: construction / event / hazard closures)
            services1.arcgis.com .../RoadClosures_active_public_.../FeatureServer  1 = lines, 0 = points
  Louisiana LaDOTD copy of its 511 events (crashes, closures, road work) with lane counts
            maps.dotd.la.gov .../Road_Closures/511_Road_Closures/FeatureServer  2 = lines, 1 = points

Each layer is read with the standard query call (where=1=1, every field, WGS84 GeoJSON, 1,000 at a
time). Points are only used for events the line layer doesn't have. Times are epoch milliseconds.
Like the 511 sites, road work and closures where a WZDx feed already has an event are dropped by
build_roadwork.py; crashes are always kept.
"""
import collections
import json
import os
import re
import sys
import time
import urllib.parse

import roadwork_511

DIRS = {"northbound": "n", "southbound": "s", "eastbound": "e", "westbound": "w", "north": "n", "south": "s",
        "east": "e", "west": "w", "nb": "n", "sb": "s", "eb": "e", "wb": "w", "both directions": "b",
        "both_directions": "b", "both": "b", "all directions": "b", "all": "b"}


def ms(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return 0
    return int(v / 1000) if v > 1e11 else int(v)


def text(v):
    return "" if v is None or str(v).strip().lower() in ("null", "none") else str(v).strip()


def kind_of(*words):
    """Event type from free text: "incident", "closure" or "work-zone"."""
    w = " ".join(text(x) for x in words).lower()
    if re.search(r"crash|accident|incident|collision|disabled|stall|debris|fire|hazmat|spill|overturn", w):
        return "incident"
    if re.search(r"construct|roadwork|road work|maint|paving|bridge work|utility", w):
        return "work-zone"
    return "closure"


# --- per-source field mapping: properties -> dict of event fields (geometry added by the caller) ----

def maryland(p, now=0):
    flags = [k for k in ("Construction", "Accident", "Fire", "Water", "Hazmat", "Ice", "Snow", "Trees", "Wire",
                         "Debris", "Parade", "Special", "Weather", "Farmers", "Block") if str(p.get(k)) == "1"]
    ctype = text(p.get("ClosureType")).lower()
    imp = "some-closed" if "lane" in ctype else "closed" if ctype else "unknown"
    t = "incident" if {"Accident", "Fire", "Hazmat", "Wire", "Trees", "Debris"} & set(flags) else \
        "work-zone" if "Construction" in flags else "closure"
    why = ", ".join(f.lower() for f in flags)
    summary = text(p.get("closureSummary") or p.get("ClosureSummary") or p.get("typeSummary"))
    return {
        "id": text(p.get("RC_GUID")).strip("{}") or text(p.get("OBJECTID")),
        "t": t, "imp": imp,
        "rd": text(p.get("RoadName")), "dir": DIRS.get(text(p.get("Direction")).lower(), ""),
        "s": ms(p.get("ClosureStart")), "e": ms(p.get("ClosureEnd")),
        "from": text(p.get("CrossStreet1")), "to": text(p.get("CrossStreet2")),
        "x": " - ".join(x for x in (summary or why, text(p.get("Comments"))) if x),
        "src": text(p.get("Jurisdiction")) or "Maryland SHA",
    }


def maine(p, now=0):
    if text(p.get("activeincid")).lower() == "no":
        return None
    sub = text(p.get("subtype")).upper()
    t = "work-zone" if "CONSTRUCTION" in sub else "incident" if "HAZARD" in sub else "closure"
    alt = text(p.get("altroute"))
    return {
        "id": text(p.get("closureid") or p.get("identifier") or p.get("globalid")).strip("{}"),
        "t": t, "imp": "closed",
        "rd": text(p.get("street")), "dir": DIRS.get(text(p.get("direction")).lower(), ""),
        "s": ms(p.get("starttime")), "e": ms(p.get("endtime")),
        "from": "", "to": "",
        "x": " - ".join(x for x in (text(p.get("description")), f"Detour: {alt}" if alt else "") if x),
        "src": text(p.get("reference")) or "MaineDOT",
    }


def louisiana(p, now):
    """The layer keeps old events too ("Ended"), and crashes nobody closed out stay "Confirmed": drop
    incidents not updated for a day and anything else not updated for 30 days that has no end date."""
    status = text(p.get("EventStatus")).lower()
    if status in ("ended", "cleared", "closed", "inactive", "resolved"):
        return None
    if re.search(r"weather|special event", text(p.get("EventType")).lower()) or \
            re.search(r"truck restriction|fog|smoke", text(p.get("EventSubType")).lower()):
        return None  # not a closure or crash (weather alerts and size/weight limits)
    t = kind_of(p.get("EventType"), p.get("EventSubType"))
    updated = ms(p.get("EventLastUpdatedUTC") or p.get("EventCreatedOnUTC"))
    end = ms(p.get("EventClosureEndDateUTC") or p.get("EventEndDateUTC"))
    if updated and t == "incident" and updated < now - 86400 and not (end and end > now):
        return None
    if updated and not end and updated < now - 30 * 86400:
        return None
    sub = text(p.get("EventSubType"))
    try:
        closed, open_ = int(p.get("LanesClosed") or 0), int(p.get("LanesOpen") or 0)
    except (TypeError, ValueError):
        closed, open_ = 0, 0
    # LaneStatus is 1 on every row, so the counts decide.
    if "closure" in sub.lower() or (closed and not open_):
        imp = "closed"
    elif closed:
        imp = "some-closed"
    else:
        # Counts missing: the description says it ("1 Right lane blocked.", "All lanes closed.")
        imp, closed, _ = roadwork_511.impact({"LanesAffected": text(p.get("Description"))})
    sub = text(p.get("EventSubType"))
    desc = text(p.get("Description") or p.get("EventName"))
    if t == "incident" and sub and sub.lower() not in desc.lower():
        desc = f"{sub}: {desc}" if desc else sub
    return {
        "id": text(p.get("EventID") or p.get("EventUID")),
        "t": t, "imp": imp, "lc": closed if imp == "some-closed" else 0,
        "rd": text(p.get("RoadName")), "dir": DIRS.get(text(p.get("TravelDirection")).lower(), ""),
        "s": ms(p.get("EventClosureStartDateUTC") or p.get("EventStartDateUTC")),
        "e": end,
        "from": text(p.get("FromCrossStreet")), "to": "",
        "x": desc, "src": text(p.get("OwnerName")) or "LaDOTD 511",
    }


SOURCES = [
    {"feedname": "md-sha-closures", "state": "maryland", "org": "Maryland SHA", "map": maryland,
     "bases": ["https://geodata.md.gov/appdata/rest/services/SHA_RoadClosure/RoadClosureActive/MapServer",
               "https://mdgeodata.md.gov/appdata/rest/services/SHA_RoadClosure/RoadClosureActive/MapServer"],
     "lines": 1, "points": 0, "key": "RC_GUID"},
    {"feedname": "me-dot-closures", "state": "maine", "org": "MaineDOT", "map": maine,
     "bases": ["https://services1.arcgis.com/0MSEUqKaxRlEPj5g/ArcGIS/rest/services/RoadClosures_active_public_f26b277cbb6f468dbee666b04b0d0f4c/FeatureServer",
               "https://gistest.maine.gov/arcgis/rest/services/Hosted/RoadClosures_active_public/FeatureServer"],
     "lines": 1, "points": 0, "key": "closureid"},
    {"feedname": "la-dotd-511", "state": "louisiana", "org": "LaDOTD 511", "map": louisiana,
     "bases": ["https://maps.dotd.la.gov/gdw/rest/services/Road_Closures/511_Road_Closures/FeatureServer"],
     "lines": 2, "points": 1, "key": "EventID",
     # The layers hold years of events; ask only for ones updated in the last 30 days.
     "where": lambda now: "EventStatus <> 'Ended' AND EventLastUpdatedUTC > TIMESTAMP '"
                          + time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now - 30 * 86400)) + "'"},
]


def feeds():
    return [dict(s, url=s["bases"][0], version="arcgis", kind="arcgis") for s in SOURCES]


def coords(geom):
    if not isinstance(geom, dict):
        return []
    t, c = geom.get("type"), geom.get("coordinates")
    try:
        if t == "Point":
            return [(c[1], c[0])]
        if t == "LineString":
            return [(p[1], p[0]) for p in c]
        if t == "MultiLineString":
            return [(p[1], p[0]) for line in c for p in line]
        if t == "MultiPoint":
            return [(p[1], p[0]) for p in c]
    except (TypeError, IndexError):
        return []
    return []


def query(get, base, layer, where="1=1"):
    """Every feature of one layer as GeoJSON features (1,000 per page)."""
    out, offset = [], 0
    while True:
        q = urllib.parse.urlencode({"where": where, "orderByFields": "OBJECTID DESC", "outFields": "*", "outSR": 4326, "f": "geojson",
                                    "returnGeometry": "true", "resultOffset": offset, "resultRecordCount": 1000})
        data = get(f"{base}/{layer}/query?{q}")
        try:
            doc = json.loads(data.decode("utf-8-sig"))
        except ValueError:
            head = re.sub(r"\s+", " ", data[:400].decode("utf-8", "replace")).strip()
            raise ValueError(f"layer {layer}: not JSON ({len(data):,} bytes): {head[:200]}") from None
        if isinstance(doc, dict) and doc.get("error"):
            raise RuntimeError(f"layer {layer}: {str(doc['error'].get('message') or doc['error'])[:120]}")
        feats = doc.get("features") or []
        out += feats
        more = doc.get("exceededTransferLimit") or (doc.get("properties") or {}).get("exceededTransferLimit")
        if not more or not feats or offset > 50000:
            return out
        offset += len(feats)


def describe(name, feats):
    C = collections.Counter
    props = [f.get("properties") or {} for f in feats]
    keys = ("ClosureType", "typeSummary", "Direction", "Jurisdiction", "subtype", "direction", "activeincid",
            "EventType", "EventSubType", "EventStatus", "LaneStatus", "TravelDirection", "Severity")
    print(f"{name}: {len(feats)} features, geometry {C((f.get('geometry') or {}).get('type') for f in feats).most_common()}", file=sys.stderr)
    for k in keys:
        if any(k in p for p in props):
            print(f"  {k}: {C(str(p.get(k))[:40] for p in props).most_common(10)}", file=sys.stderr)


def read(src, layers, now, simplify, clean_text, lookahead_days):
    """{"lines": [features], "points": [features]} -> compact events."""
    out, seen = [], set()
    for which in ("lines", "points"):
        for f in layers.get(which) or []:
            p = f.get("properties") or {}
            k = text(p.get(src["key"]))
            if which == "points" and k and k in seen:
                continue
            ev = src["map"](p, now)
            if not ev:
                continue
            g = simplify(coords(f.get("geometry")))
            if not g:
                try:
                    g = [(float(p["Latitude"]), float(p["Longitude"]))]
                except (KeyError, TypeError, ValueError):
                    continue
            if ev["e"] and ev["e"] < now - 3600:
                continue
            if ev["s"] and ev["s"] > now + lookahead_days * 86400:
                continue
            seen.add(k)
            out.append({
                "id": f"{src['feedname']}:{ev['id'] or k or len(out)}"[:80],
                "t": ev["t"], "imp": ev["imp"],
                "rd": clean_text(ev["rd"])[:80], "dir": ev["dir"],
                "lc": ev.get("lc", 0), "side": "", "v": 0,
                "s": ev["s"], "e": ev["e"], "wk": 0,
                "from": clean_text(ev["from"])[:60], "to": clean_text(ev["to"])[:60],
                "x": clean_text(ev["x"]), "src": clean_text(ev["src"]) or src["org"],
                "g": [[round(a, 5), round(b, 5)] for a, b in g],
            })
    return out


def fetch(feed, now, get, **kw):
    t0 = time.time()
    last, best = None, None
    where = feed.get("where", "1=1")
    where = where(now) if callable(where) else where
    for base in feed["bases"]:  # some services have a second copy; keep the one with more in it
        try:
            layers = {"lines": query(get, base, feed["lines"], where), "points": query(get, base, feed["points"], where)}
        except Exception as e:  # noqa: BLE001 - try the other copy of the service
            last = f"{type(e).__name__}: {e}"
            continue
        if os.environ.get("ROADWORK_511_DEBUG"):
            for which, feats in layers.items():
                describe(f"{feed['feedname']} {which} ({urllib.parse.urlsplit(base).netloc})", feats)
        if best is None or sum(map(len, layers.values())) > sum(map(len, best.values())):
            best = layers
    if best is None:
        raise RuntimeError(last or "no answer")
    return read(feed, best, now, **kw), round(time.time() - t0, 1)
