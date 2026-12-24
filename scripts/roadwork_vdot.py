"""Virginia crashes and incidents from VDOT SmarterRoads (TMDD XML, needs a SmarterRoads token).

VDOT's WZDx feed has road work only. Crashes, disabled vehicles and other incidents are a separate
SmarterRoads dataset ("VDOT Incidents", filtered), served by the same Iteris gateway:
  https://data.511-atis-ttrip-prod.iteriscloud.com/smarterRoads/incidentFiltered/incidentFilteredTMDD/current/incidentFiltered_tmdd.xml?token=T

Token, in order of preference:
  1. a "vdot-incidents" entry in the WZDX_FEED_URLS secret: the SmarterRoads link for that dataset
     (with tokenStringParam=T), a gateway link with token=T, or the bare token;
  2. the token already in the "vdot" (work zone) entry, in case one token covers both datasets.
Each token is tried in that order; the feed status says which one worked. Tokens are never logged.
"""
import collections
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET

import roadwork_511

URL = "https://data.511-atis-ttrip-prod.iteriscloud.com/smarterRoads/incidentFiltered/incidentFilteredTMDD/current/incidentFiltered_tmdd.xml"
NAME = "vdot-incidents"
CLOSURES_URL = "https://data.511-atis-ttrip-prod.iteriscloud.com/smarterRoads/other/vDOTRoadClosures/current/RoadClosures_current.json"
CLOSURES = "vdot-closures"
ORG = "Virginia DOT (SmarterRoads)"
STALE_S = 24 * 3600  # an incident nobody has touched in a day is almost always over
TYPES = {"accidentsandincidents": "incident", "obstruction": "incident", "disasters": "incident",
         "roadwork": "work-zone", "closures": "closure", "restrictions": "restriction"}


def token_of(value):
    """A SmarterRoads portal link, a gateway link or a bare token -> the token."""
    value = (value or "").strip().replace("&amp;", "&")
    if "://" not in value:
        return value
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(value).query)
    for k in ("tokenStringParam", "token"):
        if q.get(k):
            return q[k][0]
    return ""


def split_overrides(overrides):
    """Take "vdot-incidents" and "vdot-closures" out of the secret (so they aren't read as WZDx feeds).
    Returns ({name: token}, rest)."""
    rest, own = dict(overrides), {}
    for name in (NAME, CLOSURES):
        v = rest.pop(name, None)
        if isinstance(v, dict):
            v = v.get("url", "")
        if v:
            own[name] = token_of(v)
    return own, rest


def feeds(own_tokens, wzdx_feeds):
    """One feed per dataset that has a token of its own; the work zone token is tried as a fallback."""
    if isinstance(own_tokens, str):
        own_tokens = {NAME: own_tokens} if own_tokens else {}
    vdot = next((f for f in wzdx_feeds if f.get("feedname") == "vdot"), None)
    wz = token_of(vdot.get("url", "")) if vdot else ""
    out = []
    for name, kind in ((NAME, "vdot"), (CLOSURES, "vdotclosures")):
        own = own_tokens.get(name, "")
        tokens = ([("own", own)] if own else []) + ([("work zone", wz)] if wz and wz != own else [])
        if tokens and (own or name == NAME):
            out.append({"feedname": name, "state": "virginia", "org": ORG, "kind": kind, "tokens": tokens})
    return out


def local(tag):
    return tag.split("}", 1)[-1]


def kids(el, name):
    return [c for c in el if local(c.tag) == name] if el is not None else []


def first(el, *path):
    for name in path:
        if el is None:
            return None
        el = next(iter(kids(el, name)), None)
    return el


def find_all(el, name):
    return [e for e in el.iter() if local(e.tag) == name] if el is not None else []


def txt(el):
    return (el.text or "").strip() if el is not None else ""


def coord(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x / 1e6 if abs(x) > 1000 else x  # TMDD uses micro-degrees


def when(el, iso):
    """TMDD time: ISO text, or date (YYYYMMDD) + time (HHMMSS[.ss]) + offset (+/-HHMM) children."""
    if el is None:
        return 0
    if len(el):
        d, t, off = txt(first(el, "date")), txt(first(el, "time")), txt(first(el, "offset"))
        if not d:
            return 0
        try:
            stamp = dt.datetime.strptime(d + (t or "000000")[:6], "%Y%m%d%H%M%S")
            tz = dt.timezone.utc
            if re.fullmatch(r"[+-]\d{4}", off):
                sign = -1 if off[0] == "-" else 1
                tz = dt.timezone(sign * dt.timedelta(hours=int(off[1:3]), minutes=int(off[3:5])))
            elif not off:
                tz = dt.timezone(dt.timedelta(hours=-5))  # Virginia; DST error is at most an hour
            return int(stamp.replace(tzinfo=tz).timestamp())
        except ValueError:
            return 0
    return iso(txt(el)) or 0


DIRS = {"n": "n", "s": "s", "e": "e", "w": "w", "b": "b"}


def direction(v):
    v = v.lower().replace("-", " ").replace("_", " ")
    if "both" in v or "all" in v:
        return "b"
    for word, d in (("north", "n"), ("south", "s"), ("east", "e"), ("west", "w")):
        if word in v:
            return d
    return DIRS.get(v[:1], "") if len(v) <= 2 else ""


def read_events(data, feed, now, simplify, clean_text, iso_time, lookahead_days):
    root = ET.fromstring(data)
    incs = find_all(root, "incidentDescription")
    if os.environ.get("ROADWORK_511_DEBUG"):
        describe(incs, feed["feedname"])
    out, seen = [], set()
    for inc in incs:
        inc_id = txt(first(inc, "header", "senderIncidentID")) or txt(first(inc, "header", "messageID"))
        for atis in find_all(inc, "atisReport"):
            status = txt(first(atis, "status")).lower()
            if any(w in status for w in ("clear", "closed", "ended", "cancel", "inactive", "resolved")):
                continue
            head = first(atis, "head")
            rid = txt(first(head, "id")) or inc_id
            if rid in seen:
                continue
            loc = first(atis, "location")
            pt = first(loc, "pointLocation")
            geo = first(pt, "geoLocationPoint")
            lat, lon = coord(txt(first(geo, "latitude"))), coord(txt(first(geo, "longitude")))
            if lat is None or lon is None or not (35 < lat < 40 and -84 < lon < -75):
                continue
            pts = [(lat, lon)]
            g = simplify(pts)
            if not g:
                continue
            typ = first(atis, "typeEvent")
            t = next((TYPES[local(c.tag).lower()] for c in (typ if typ is not None else []) if local(c.tag).lower() in TYPES), "incident")
            what = " ".join(txt(c) for c in (typ if typ is not None else []))
            if what.strip().lower() == "closed":
                t = "closure"
            updated = when(first(head, "updateTime"), iso_time) if head is not None else 0
            s = when(first(atis, "startTime"), iso_time)
            e = when(first(atis, "endTime"), iso_time) or when(first(atis, "expectedEndTime"), iso_time)
            if e and e < now - 3600:
                continue
            if not e and max(s, updated) and max(s, updated) < now - STALE_S:
                continue
            if s and s > now + lookahead_days * 86400:
                continue
            lei = first(atis, "localEventInformation")
            msg = clean_text(txt(first(lei, "five11Message")))
            more = clean_text(txt(first(lei, "five11AdditionalText")))
            lane_text = " ".join(txt(x) for x in find_all(atis, "lanesAffected") + find_all(atis, "laneStatus")
                                 + find_all(atis, "lanesStatus"))
            imp, lc, side = roadwork_511.impact({"LanesAffected": " ".join((lane_text, msg, more))})
            if imp == "unknown" and t == "closure":
                imp = "closed"
            lrp = first(pt, "linearReferencePoint")
            dir_ = direction(txt(first(lrp, "travelDirection")) or txt(first(atis, "travelDirection")))
            road = txt(first(first(loc, "routeLocation"), "locationName")) or txt(first(pt, "pointName"))
            x = msg or clean_text(what) or "Incident"
            if more and more not in x:
                x = f"{x} - {more}"
            seen.add(rid)
            out.append({
                "id": f"{feed['feedname']}:{rid or len(out)}"[:80],
                "t": t, "imp": imp,
                "rd": clean_text(road)[:80],
                "dir": dir_, "lc": lc, "side": side, "v": 0, "s": s, "e": e, "wk": 0, "from": "", "to": "",
                "x": x[:400],
                "src": feed["org"],
                "g": [[round(a, 5), round(b, 5)] for a, b in g],
            })
    return out


def describe(incs, name):
    """Test builds: which values VDOT uses (no token, no free text beyond a few short samples)."""
    C = collections.Counter
    print(f"{name}: {len(incs)} incidents", file=sys.stderr)
    print(f"  typeEvent: {C(local(c.tag) + '=' + txt(c) for i in incs for t in find_all(i, 'typeEvent') for c in t).most_common(15)}", file=sys.stderr)
    for tag in ("status", "severity", "travelDirection", "lanesAffected", "laneStatus"):
        print(f"  {tag}: {C(txt(s) for i in incs for s in find_all(i, tag)).most_common(10)}", file=sys.stderr)
    for tag in ("startTime", "updateTime", "endTime", "expectedEndTime"):
        el = next((e for i in incs for e in find_all(i, tag)), None)
        if el is not None:
            print(f"  {tag} sample: {txt(el)!r} children {[local(c.tag) + '=' + txt(c) for c in el]}", file=sys.stderr)
    print(f"  messages: {[txt(s)[:90] for i in incs[:6] for s in find_all(i, 'five11Message')]}", file=sys.stderr)
    if incs:
        print(f"  first incident tags: {sorted(set(local(e.tag) for e in incs[0].iter()))[:80]}", file=sys.stderr)


def fetch(feed, now, get, **kw):
    t0 = time.time()
    tried = []
    for label, token in feed["tokens"]:
        try:
            data = get(URL + "?" + urllib.parse.urlencode({"token": token}),
                       headers={"Accept": "application/xml, text/xml, */*"})
        except RuntimeError as e:
            tried.append(f"{label} token: {e}")
            continue
        if not data.lstrip().startswith(b"<"):
            tried.append(f"{label} token: not XML ({data[:60]!r})")
            continue
        evs = read_events(data, feed, now, **kw)
        if label != "own":
            print(f"{NAME}: read with the {label} token", file=sys.stderr)
        return evs, round(time.time() - t0, 1)
    raise RuntimeError("; ".join(tried) + " - subscribe to the VDOT incidents dataset on SmarterRoads")


# --- road closures (JSON, "orci:" fields) -------------------------------------------------------

def records(doc):
    """The closure list, wherever it sits: a list, {"roadClosures": [...]}, or a dict keyed by id."""
    if isinstance(doc, dict):
        for k in ("roadClosures", "RoadClosures", "features", "data", "items", "records"):
            if k in doc:
                return records(doc[k])
        vals = list(doc.values())
        if vals and all(isinstance(v, dict) for v in vals):
            if any(any(str(k).startswith("orci:") for k in v) for v in vals):
                return [dict(v, record_id=k) for k, v in doc.items()]
            for v in vals:  # one more level down
                got = records(v)
                if got:
                    return got
        return [doc] if any(str(k).startswith("orci:") for k in doc) else []
    if isinstance(doc, list):
        return [r.get("properties", r) if isinstance(r, dict) else r for r in doc if isinstance(r, dict)]
    return []


def flat(d, prefix=""):
    out = {}
    for k, v in (d.items() if isinstance(d, dict) else []):
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(flat(v, key + "_"))
        else:
            out[key] = v
    return out


def pick(f, *names):
    """First field whose name ends with one of names (namespace prefixes vary: orci:, gml:)."""
    for n in names:
        for k, v in f.items():
            if (k == n or k.endswith(":" + n) or k.endswith("_" + n)) and v not in (None, "", []):
                return v
    return None


def pos(v):
    """gml:pos "lat lon" text or [lat, lon] -> (lat, lon) in Virginia, else None."""
    try:
        a, b = (v.split() if isinstance(v, str) else v)[:2]
        a, b = float(a), float(b)
    except (TypeError, ValueError, AttributeError):
        return None
    for lat, lon in ((a, b), (b, a)):
        if 35 < lat < 40 and -84 < lon < -75:
            return lat, lon
    return None


def closure_points(f):
    pts = []
    for side in ("start", "end"):
        p = next((pos(v) for k, v in f.items() if side in k.lower() and k.endswith("pos")), None)
        if p and p not in pts:
            pts.append(p)
    if not pts:
        p = next((pos(v) for k, v in f.items() if k.endswith("pos")), None)
        pts = [p] if p else []
    return pts


def shape(doc, depth=0):
    if depth > 3:
        return "..."
    if isinstance(doc, dict):
        ks = list(doc)
        return "{" + ", ".join(f"{k!r}: {shape(doc[k], depth + 1)}" for k in ks[:4]) + (f", ... {len(ks)} keys" if len(ks) > 4 else "") + "}"
    if isinstance(doc, list):
        return f"[{len(doc)} x {shape(doc[0], depth + 1) if doc else ''}]"
    return type(doc).__name__


def read_closures(doc, feed, now, simplify, clean_text, iso_time, lookahead_days):
    rows = [flat(r) for r in records(doc)]
    if os.environ.get("ROADWORK_511_DEBUG"):
        print(f"  layout: {shape(doc)[:1500]}", file=sys.stderr)
        print(f"  distinct event ids: {len(set(str(r.get('orci:event_id')) for r in rows))}, record ids: {len(set(str(r.get('record_id')) for r in rows))}", file=sys.stderr)
        describe_closures(rows, feed["feedname"])
    out, seen = [], set()
    for f in rows:
        if len(f) <= 1:
            continue  # VDOT lists incident and weather ids with empty bodies
        # The file has shown the same body under hundreds of ids: count each event once.
        key = str(pick(f, "event_id", "datagateway_oid") or "") or json.dumps(f, sort_keys=True, default=str)
        if key in seen:
            continue
        seen.add(key)
        status = str(pick(f, "status") or "").lower()
        if any(w in status for w in ("clear", "ended", "cancel", "inactive", "complete")):
            continue
        pts = closure_points(f)
        g = simplify(pts) if pts else []
        if not g:
            continue
        s = iso_time(pick(f, "start_time", "startTime", "start_date")) or 0
        e = iso_time(pick(f, "stop_time", "end_time", "endTime", "end_date", "expected_end_time")) or 0
        if e and e < now - 3600:
            continue
        if s and s > now + lookahead_days * 86400:
            continue
        text = clean_text(str(pick(f, "template_511_text", "five11Message", "description", "comments") or ""))
        # lanes_condition says "closed" even for one lane, so the 511 text decides how much is closed.
        imp, lc, side = roadwork_511.impact({"LanesAffected": text})
        if imp == "open":
            imp = "unknown"
        kind = str(pick(f, "type_event") or "").lower() + " " + str(pick(f, "event_category") or "").lower()
        rid = pick(f, "event_id", "record_id", "id") or len(out)
        out.append({
            "id": f"{feed['feedname']}:{rid}"[:80],
            "t": "work-zone" if re.search(r"work|construction|project|\bplanned|paving|marking|bridge", kind) else "closure",
            "imp": imp,
            "rd": clean_text(str(pick(f, "route_name", "roadway_name", "road") or ""))[:80],
            "dir": direction(str(pick(f, "direction", "travel_direction") or "")),
            "lc": lc, "side": side, "v": 0, "s": s, "e": e, "wk": 0,
            "from": clean_text(str(pick(f, "from_intersection") or ""))[:120],
            "to": clean_text(str(pick(f, "to_intersection") or ""))[:120],
            "x": (text or "Road closed")[:400],
            "src": feed["org"],
            "g": [[round(a, 5), round(b, 5)] for a, b in g],
        })
    return out


def describe_closures(rows, name):
    C = collections.Counter
    print(f"{name}: {len(rows)} closures", file=sys.stderr)
    if rows:
        print(f"  fields: {sorted(set(k for r in rows[:50] for k in r))[:80]}", file=sys.stderr)
        full = next((r for r in rows if len(r) > 5), rows[0])
        print(f"  sample: {json.dumps(full, default=str)[:2500]}", file=sys.stderr)
        for k in sorted(full):
            vals = C(str(r.get(k))[:40] for r in rows)
            if len(vals) <= 12:
                print(f"  {k}: {vals.most_common(12)}", file=sys.stderr)
    for n in ("type_event", "status", "severity", "direction"):
        print(f"  {n}: {C(str(pick(r, n)) for r in rows).most_common(10)}", file=sys.stderr)
    for n in ("start_time", "end_time", "update_time"):
        print(f"  {n} sample: {next((pick(r, n) for r in rows if pick(r, n)), None)!r}", file=sys.stderr)
    print(f"  messages: {[str(pick(r, 'template_511_text'))[:90] for r in rows[:5]]}", file=sys.stderr)


def fetch_closures(feed, now, get, **kw):
    t0 = time.time()
    tried = []
    for label, token in feed["tokens"]:
        try:
            data = get(CLOSURES_URL + "?" + urllib.parse.urlencode({"token": token}))
            doc = json.loads(data)
        except (RuntimeError, ValueError) as e:
            tried.append(f"{label} token: {str(e)[:80]}")
            continue
        return read_closures(doc, feed, now, **kw), round(time.time() - t0, 1)
    raise RuntimeError("; ".join(tried) + " - subscribe to the VDOT road closures dataset on SmarterRoads")
