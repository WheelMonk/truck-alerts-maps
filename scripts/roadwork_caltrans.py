"""Reads California's lane and road closures from the Caltrans Lane Closure System (LCS), for
build_roadwork.py. No key needed.

Caltrans publishes one JSON file per district (12), refreshed every 5 minutes, on its Commercial
Wholesale Web Portal: https://cwwp2.dot.ca.gov/data/dN/lcs/lcsStatusDNN.json
Format: https://cwwp2.dot.ca.gov/documentation/lcs/lcs-field-description.htm
  data[].lcs.location   travelFlowDirection, begin{...}, end{...} (district, route, lat/lon, names)
  data[].lcs.closure    typeOfClosure (Lane / Full / One-way / Alternating), facility, typeOfWork,
                        lanesClosed, totalExistingLanes, closureTimestamp {start/end epoch},
                        code1097 (started), code1098 (ended), code1022 (cancelled)
Field names inside begin/end carry the prefix ("beginLatitude"); both spellings are read.

What's kept: closures on the main road ("Mainline"; ramps and connectors are left out because a
ramp closure next to the freeway would sound like the freeway is closed), not ended or cancelled,
and starting within the look-ahead window. They're road work, so t = "work-zone".
Free data; Caltrans asks users to read its Conditions of Use (dot.ca.gov/conditions-of-use).
"""
import collections
import json
import os
import re
import sys
import time

URL = "https://cwwp2.dot.ca.gov/data/d{n}/lcs/lcsStatusD{n:02d}.json"
DISTRICTS = range(1, 13)
DIRS = {"north": "n", "south": "s", "east": "e", "west": "w", "north/south": "b", "east/west": "b"}
# typeOfClosure: "Lane", "Full", "One-Way Traffic" (one lane, flaggers), "Alternating Lanes" (lanes
# closed in turn), "Moving" (rolling lane closure, e.g. striping), "Traffic Break" (rolling slowdown).
CLOSURE = {"full": "closed", "lane": "some-closed", "one-way traffic": "alternating", "one-way": "alternating",
           "alternating lanes": "some-closed", "moving": "some-closed", "traffic break": "unknown"}
# facility: "Mainline", "Conventional Hwy", "Toll Bridge", "Tunnels/Tubes" are kept.
SKIP_FACILITY = re.compile(r"ramp|connector|collector|frontage|surface|rest area|ferry|sidewalk|bike|park", re.I)


def lanes(text, total):
    """lanesClosed text ("All", "2, RShoulder", "1, 2, 3", "Left HOV", "LShoulder, RShoulder") ->
    (impact or None, lanes closed, side). Caltrans numbers lanes from the left (lane 1 = fast lane)."""
    t = str(text or "").strip().lower()
    if not t or t in ("null", "not reported"):
        return None, 0, ""
    if t == "all":
        return "closed", 0, ""
    parts = [p.strip() for p in t.split(",") if p.strip()]
    nums = [int(p) for p in parts if p.isdigit()]
    travel = len(nums) + sum(1 for p in parts if "hov" in p or "auxiliary" in p or "express" in p)
    if not travel:
        return ("open", 0, "") if all("shoulder" in p or "median" in p or "sidewalk" in p for p in parts) else (None, 0, "")
    if total and travel >= total:
        return "closed", 0, ""
    side = ""
    if nums and total:
        left = sum(1 for n in nums if n <= total / 2)
        side = "left" if left > len(nums) - left else "right" if left < len(nums) - left else ""
    elif any("left" in p for p in parts):
        side = "left"
    return "some-closed", travel, side


def feeds():
    return [{"feedname": f"caltrans-d{n:02d}", "state": "california", "org": f"Caltrans District {n}",
             "url": URL.format(n=n), "version": "lcs", "kind": "caltrans"} for n in DISTRICTS]


def field(d, name, prefix=""):
    """d["beginLatitude"] or d["Latitude"] or d["latitude"]."""
    if not isinstance(d, dict):
        return None
    for k in (prefix + name, prefix + name[:1].upper() + name[1:], name, name[:1].lower() + name[1:]):
        if k in d:
            return d[k]
    low = (prefix + name).lower()
    return next((v for k, v in d.items() if k.lower() in (low, name.lower())), None)


def truthy(v):
    return v is True or str(v).strip().lower() in ("true", "1", "yes", "y")


def num(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def flag(closure, code):
    """code1098 = {"isCode1098": "true", ...}"""
    c = field(closure, code)
    return truthy(field(c, "is" + code[:1].upper() + code[1:])) if isinstance(c, dict) else truthy(c)


def point(loc, which):
    p = field(loc, which)
    try:
        lat, lon = float(field(p, "Latitude", which)), float(field(p, "Longitude", which))
    except (TypeError, ValueError):
        return None
    return (lat, lon) if lat and lon and -90 <= lat <= 90 else None


def road(p, which):
    r = str(field(p, "Route", which) or "").strip()
    suffix = str(field(p, "RouteSuffix", which) or "").strip()
    if r.isdigit() or re.fullmatch(r"\d+[A-Za-z]?", r):
        r = f"Route {r}"  # the files don't say whether 5 is I-5, US or a state route
    return (r + (suffix if suffix and suffix.lower() not in ("null", "none", "n/a") else "")).strip()


def describe(rows, name):
    """Test builds: which values the district uses in the fields we read."""
    C = collections.Counter
    lcs = [r.get("lcs") for r in rows if isinstance(r, dict) and isinstance(r.get("lcs"), dict)]
    cl = [x.get("closure") or {} for x in lcs]
    lo = [x.get("location") or {} for x in lcs]
    print(f"{name}: {len(rows)} rows; begin fields {sorted((lo[0].get('begin') or {}).keys()) if lo else []}", file=sys.stderr)
    for k, src in (("typeOfClosure", cl), ("facility", cl), ("typeOfWork", cl), ("lanesClosed", cl), ("travelFlowDirection", lo)):
        print(f"  {k}: {C(str(field(x, k))[:40] for x in src).most_common(10)}", file=sys.stderr)
    print(f"  ended {sum(flag(x, 'code1098') for x in cl)} cancelled {sum(flag(x, 'code1022') for x in cl)} started {sum(flag(x, 'code1097') for x in cl)}"
          f"  timestamps e.g. {[field(x, 'closureTimestamp') for x in cl[:1]]}", file=sys.stderr)


def read_events(doc, feed, now, simplify, clean_text, lookahead_days):
    rows = doc.get("data") if isinstance(doc, dict) else doc
    if not isinstance(rows, list):
        raise ValueError("no data list")
    if os.environ.get("ROADWORK_511_DEBUG"):
        describe(rows, feed["feedname"])
    out = []
    for row in rows:
        lcs = row.get("lcs") if isinstance(row, dict) else None
        if not isinstance(lcs, dict):
            continue
        loc, c = lcs.get("location") or {}, lcs.get("closure") or {}
        if flag(c, "code1098") or flag(c, "code1022"):
            continue  # ended or cancelled
        facility = str(field(c, "facility") or "")
        if SKIP_FACILITY.search(facility):
            continue
        ts = field(c, "closureTimestamp") or {}
        s = num(field(ts, "closureStartEpoch"))
        e = 0 if truthy(field(ts, "isClosureEndIndefinite")) else num(field(ts, "closureEndEpoch"))
        if e and e < now - 3600:
            continue
        if s and s > now + lookahead_days * 86400:
            continue
        pts = [p for p in (point(loc, "begin"), point(loc, "end")) if p]
        if len(pts) == 2 and pts[0] == pts[1]:
            pts = pts[:1]
        g = simplify(pts)
        if not g:
            continue
        kind = str(field(c, "typeOfClosure") or "").strip().lower()
        imp = CLOSURE.get(kind, "unknown")
        total = num(field(c, "totalExistingLanes"))
        by_lanes, lc, side = lanes(field(c, "lanesClosed"), total)
        if imp != "closed" and by_lanes == "closed":
            imp = "closed"
        elif imp in ("some-closed", "unknown") and by_lanes:
            imp = by_lanes
        begin, end = field(loc, "begin") or {}, field(loc, "end") or {}
        work = clean_text(field(c, "typeOfWork"))
        desc = clean_text(field(begin, "FreeFormDescription", "begin"))
        x = clean_text(" - ".join(t for t in (work, desc) if t and t.lower() not in ("null", "not reported")))
        cid = field(c, "closureID") or lcs.get("index") or f"{g[0][0]},{g[0][1]}"
        out.append({
            "id": f"{feed['feedname']}:{cid}:{field(c, 'logNumber') or ''}"[:80],
            "t": "work-zone",
            "imp": imp,
            "rd": road(begin, "begin")[:80],
            "dir": DIRS.get(re.sub(r"\s+", "", str(field(loc, "travelFlowDirection") or "")).lower(), ""),
            "lc": lc if imp == "some-closed" else 0,
            "side": side if imp == "some-closed" else "",
            "v": 0,
            "s": s,
            "e": e,
            "wk": 0,
            "from": clean_text(field(begin, "LocationName", "begin"))[:60],
            "to": clean_text(field(end, "LocationName", "end"))[:60] if len(g) > 1 else "",
            "x": x,
            "src": feed["org"],
            "g": [[round(a, 5), round(b, 5)] for a, b in g],
        })
    return out


def fetch(feed, now, get, **kw):
    t0 = time.time()
    data = get(feed["url"])
    try:
        doc = json.loads(data.decode("utf-8-sig"))
    except ValueError:
        head = re.sub(r"\s+", " ", data[:300].decode("utf-8", "replace"))
        raise ValueError(f"not JSON ({len(data):,} bytes): {head[:160]}")
    return read_events(doc, feed, now, **kw), round(time.time() - t0, 1)
