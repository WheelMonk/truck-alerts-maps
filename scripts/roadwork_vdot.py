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
import os
import re
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET

import roadwork_511

URL = "https://data.511-atis-ttrip-prod.iteriscloud.com/smarterRoads/incidentFiltered/incidentFilteredTMDD/current/incidentFiltered_tmdd.xml"
NAME = "vdot-incidents"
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
    """Take "vdot-incidents" out of the secret (so it isn't read as a WZDx feed)."""
    rest = dict(overrides)
    own = rest.pop(NAME, None)
    if isinstance(own, dict):
        own = own.get("url", "")
    return token_of(own or ""), rest


def feeds(own_token, wzdx_feeds):
    tokens = []
    if own_token:
        tokens.append(("own", own_token))
    vdot = next((f for f in wzdx_feeds if f.get("feedname") == "vdot"), None)
    if vdot:
        t = token_of(vdot.get("url", ""))
        if t and t != own_token:
            tokens.append(("work zone", t))
    if not tokens:
        return []
    return [{"feedname": NAME, "state": "virginia", "org": ORG, "kind": "vdot", "tokens": tokens}]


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
