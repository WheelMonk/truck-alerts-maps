"""Reads closures, incidents and road work from the state 511 sites that run on the shared
Iteris (ibi) 511 platform, for build_roadwork.py.

Every one of these sites has the same developer API: GET <site>/api/v2/get/event?key=KEY&format=json
returns a JSON list of every current event (one call per state per run, well under the
"10 calls every 60 seconds" limit some of them set). Keys are free, one per state: make an account
on the state's 511 site, then request a key on its /developers/doc page.

Keys go in the same WZDX_FEED_URLS secret as the work zone links, under "511-<state slug>":
    {"vdot": "https://...", "511-utah": "YOUR_UTAH_KEY", "511-new-york": "YOUR_NY_KEY"}
A full link (".../api/v2/get/event?key=...") works too, in place of the bare key.

What's kept (EventType): "closures" -> t "closure", "accidentsAndIncidents" -> t "incident",
"roadwork" -> t "work-zone". Special events, weather and general notices are left out.
Road work and closures that a working WZDx feed already lists at the same spot are dropped by
build_roadwork.py (the WZDx copy has lane details), unless the 511 one is a full closure and the
WZDx one isn't.
"""
import collections
import json
import os
import re
import sys
import time
import urllib.parse
from datetime import datetime
from zoneinfo import ZoneInfo

# State slug -> (site, time zone of its local-time fields, name shown as the source)
SITES = {
    "utah": ("https://udottraffic.utah.gov", "America/Denver", "UDOT Traffic"),
    "nevada": ("https://www.nvroads.com", "America/Los_Angeles", "NVRoads"),
    "arizona": ("https://az511.com", "America/Phoenix", "AZ511"),
    "alaska": ("https://511.alaska.gov", "America/Anchorage", "Alaska 511"),
    "connecticut": ("https://ctroads.org", "America/New_York", "CTroads"),
    "new-york": ("https://511ny.org", "America/New_York", "511NY"),
    # Same platform; these states' work zones already come from WZDx, but their 511 keys add
    # crashes and closures too.
    "idaho": ("https://511.idaho.gov", "America/Boise", "Idaho 511"),
    "wisconsin": ("https://511wi.gov", "America/Chicago", "511 Wisconsin"),
    "louisiana": ("https://511la.org", "America/Chicago", "511 Louisiana"),
    "georgia": ("https://511ga.org", "America/New_York", "511 Georgia"),
}
PREFIX = "511-"
SHORT = {"ut": "utah", "nv": "nevada", "az": "arizona", "ak": "alaska", "ct": "connecticut", "ny": "new-york",
         "newyork": "new-york", "id": "idaho", "wi": "wisconsin", "la": "louisiana", "ga": "georgia"}

TYPES = {"closures": "closure", "accidentsandincidents": "incident", "roadwork": "work-zone"}
DIRS = {
    "northbound": "n", "southbound": "s", "eastbound": "e", "westbound": "w",
    "both directions": "b", "all directions": "b", "both": "b", "all": "b",
    "nb": "n", "sb": "s", "eb": "e", "wb": "w", "bd": "b", "n": "n", "s": "s", "e": "e", "w": "w",
    "north": "n", "south": "s", "east": "e", "west": "w",
}
NUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "single": 1}


def split_overrides(overrides):
    """Takes the "511-<state>" entries out of the WZDX_FEED_URLS object.
    Returns (feeds for these sites, the rest of the overrides). Unknown states are reported."""
    feeds, rest, unknown = [], {}, []
    for name, value in overrides.items():
        norm = name.strip().lower().replace("_", "-").replace(" ", "-")
        if not norm.startswith(PREFIX):
            rest[name] = value
            continue
        slug = norm[len(PREFIX):]
        slug = SHORT.get(slug, slug)
        if slug not in SITES:
            unknown.append(name)
            continue
        site, tz, org = SITES[slug]
        value = (value.get("url") or value.get("key") or "") if isinstance(value, dict) else str(value or "")
        value = value.strip().replace("&amp;", "&")
        if value.startswith("http"):
            q = urllib.parse.urlsplit(value)
            key = urllib.parse.parse_qs(q.query).get("key", [""])[0]
        else:
            key = value
        feeds.append({"feedname": PREFIX + slug, "state": slug, "org": org, "site": site, "tz": tz,
                      "key": key, "version": "511", "kind": "511"})
    return feeds, rest, unknown


def urls(feed):
    k = urllib.parse.quote(feed["key"], safe="")
    yield f"{feed['site']}/api/v2/get/event?key={k}&format=json"
    # Older sites (511NY has used it for years) also answer on the first API version.
    yield f"{feed['site']}/api/GetEvents?key={k}&format=json"


def decode_polyline(s):
    """Google encoded polyline (precision 5) -> [(lat, lon)]."""
    pts, i, lat, lon = [], 0, 0, 0
    try:
        while i < len(s):
            vals = []
            for _ in range(2):
                shift = result = 0
                while True:
                    b = ord(s[i]) - 63
                    i += 1
                    result |= (b & 0x1F) << shift
                    shift += 5
                    if b < 0x20:
                        break
                vals.append(~(result >> 1) if result & 1 else result >> 1)
            lat += vals[0]
            lon += vals[1]
            pts.append((lat / 1e5, lon / 1e5))
    except IndexError:
        pass
    return [p for p in pts if -90 <= p[0] <= 90 and -180 <= p[1] <= 180]


def _local(s, tz, day_first):
    s = s.strip()
    for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %I:%M:%S %p", "%d/%m/%Y %H:%M") if day_first else \
               ("%m/%d/%Y %H:%M:%S", "%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %H:%M"):
        try:
            return int(datetime.strptime(s, fmt).replace(tzinfo=ZoneInfo(tz)).timestamp())
        except ValueError:
            continue
    return None


def parse_time(v, tz, day_first=None, iso=None):
    """Epoch seconds from the API's times: Unix seconds (v2), ISO text, or local "dd/MM/yyyy HH:mm:ss"
    (older sites; [day_first] says which way round, None = month first)."""
    if v in (None, "", 0):
        return 0
    if isinstance(v, (int, float)):
        return int(v / 1000 if v > 1e11 else v)
    s = str(v).strip()
    if re.fullmatch(r"\d{9,13}", s):
        n = int(s)
        return n // 1000 if n > 1e11 else n
    m = re.fullmatch(r"/Date\((\d+)([+-]\d{4})?\)/", s)
    if m:
        return int(m.group(1)) // 1000
    if "/" in s:
        t = _local(s, tz, bool(day_first))
        return t or 0
    return iso(s) if iso else 0


def guess_day_first(rows, tz, now):
    """Older sites write dates as text; tell dd/MM from MM/dd by which one puts "last updated"
    times in the past and nearest to now."""
    score = {True: 0, False: 0}
    for r in rows[:200]:
        s = r.get("LastUpdated") or r.get("Reported")
        if not isinstance(s, str) or "/" not in s:
            continue
        for df in (True, False):
            t = _local(s, tz, df)
            if t and t <= now + 86400 and now - t < 400 * 86400:
                score[df] += 1
    return score[True] > score[False]


def impact(r):
    """(imp, lanes closed, merge side) from IsFullClosure and the free-text LanesAffected."""
    if r.get("IsFullClosure") is True or str(r.get("IsFullClosure")).lower() == "true":
        return "closed", 0, ""
    def num(k):
        try:
            return int(float(r.get(k)))
        except (TypeError, ValueError):
            return 0
    affected, total = num("NumberOfAffectedLanes"), num("NumberOfTotalLanes")
    if affected and total and affected >= total:
        return "closed", 0, ""
    text = " ".join(str(r.get(k) or "") for k in ("LanesAffected", "LanesStatus", "ExpectedImpact"))
    # Utah puts the closure itself in TrafficRestrictions ("4700 West Full Closure", "SR 39 One-way alternating traffic").
    tr = r.get("TrafficRestrictions")
    if isinstance(tr, list):
        text += " " + " ".join(str(x.get(k) or "") for x in tr if isinstance(x, dict) for k in ("ProjectId", "Description", "Name"))
    text = text.lower()
    text = re.sub(r"\bno data\b|\bunknown\b|\bnone\b", " ", text)
    if not text.strip():
        return ("some-closed", affected, "") if affected else ("unknown", 0, "")
    if re.search(r"\b(all|both) (travel )?lanes? (are )?(closed|blocked)\b|road(way)? closed|closed to (all )?traffic|full (road )?closure", text):
        return "closed", 0, ""
    if "alternating" in text or "flagg" in text or "one-way" in text:
        return "alternating", 0, ""
    m = re.search(r"\b(\d|one|two|three|four|five|single)\s+(left|right|center|middle)?\s*(travel )?lanes?\b[^,;]*?\b(closed|blocked)", text)
    if m:
        n = int(m.group(1)) if m.group(1).isdigit() else NUM.get(m.group(1), 1)
        side = m.group(2) if m.group(2) in ("left", "right") else ""
        return "some-closed", n, side
    m = re.search(r"\b(left|right|center|middle) lanes? (closed|blocked)", text)
    if m:
        return "some-closed", 1, m.group(1) if m.group(1) in ("left", "right") else ""
    if re.search(r"lanes? (closed|blocked)|one lane open|lane closure", text) or re.fullmatch(r"\s*(blocked|closed|lane closures?)\s*", text):
        return "some-closed", affected, ""
    if "shoulder" in text or "open" in text:
        return "open", 0, ""
    return ("some-closed", affected, "") if affected else ("unknown", 0, "")


def geometry(r):
    for k in ("EncodedPolyline", "MapEncodedPolyline"):
        s = r.get(k)
        if isinstance(s, str) and s.strip():
            g = decode_polyline(s.strip())
            if g:
                return g
    pts = []
    for la, lo in (("Latitude", "Longitude"), ("LatitudeSecondary", "LongitudeSecondary")):
        try:
            p = (float(r[la]), float(r[lo]))
        except (KeyError, TypeError, ValueError):
            continue
        if p != (0.0, 0.0) and p not in pts:
            pts.append(p)
    return pts


def describe(rows, name):
    """Test builds: which values the site uses in the fields we read (never the key)."""
    C = collections.Counter
    def top(k, n=12):
        return C(str(r.get(k))[:50] for r in rows if isinstance(r, dict)).most_common(n)
    print(f"{name}: {len(rows)} rows; fields {sorted(set(k for r in rows[:50] if isinstance(r, dict) for k in r))}", file=sys.stderr)
    for k in ("EventType", "EventSubType", "DirectionOfTravel", "LanesAffected", "IsFullClosure", "Severity",
              "ExpectedImpact", "NumberOfAffectedLanes", "NumberOfTotalLanes", "TrafficRestrictions", "EventCategory"):
        print(f"  {k}: {top(k)}", file=sys.stderr)
    print(f"  polyline: {sum(1 for r in rows if isinstance(r, dict) and (r.get('EncodedPolyline') or r.get('MapEncodedPolyline')))}"
          f"  second point: {sum(1 for r in rows if isinstance(r, dict) and r.get('LatitudeSecondary'))}"
          f"  StartDate e.g. {[r.get('StartDate') for r in rows[:2] if isinstance(r, dict)]}", file=sys.stderr)


def read_events(rows, feed, now, simplify, clean_text, iso_time, lookahead_days):
    """The API's event list -> compact events in build_roadwork.py's format."""
    if isinstance(rows, dict):  # some sites wrap the list
        rows = next((v for v in rows.values() if isinstance(v, list)), [])
    if not isinstance(rows, list):
        raise ValueError("no event list")
    day_first = guess_day_first(rows, feed["tz"], now)
    if os.environ.get("ROADWORK_511_DEBUG"):
        describe(rows, feed["feedname"])
    out = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        t = TYPES.get(str(r.get("EventType") or "").replace(" ", "").lower())
        if not t:
            continue
        g = simplify(geometry(r))
        if not g:
            continue
        s = parse_time(r.get("StartDate"), feed["tz"], day_first, iso_time)
        e = parse_time(r.get("PlannedEndDate"), feed["tz"], day_first, iso_time)
        if e and e < now - 3600:
            continue
        if s and s > now + lookahead_days * 86400:
            continue
        imp, lc, side = impact(r)
        restr = r.get("Restrictions") if isinstance(r.get("Restrictions"), dict) else {}
        try:
            v = int(round(float(restr.get("Speed")) / 5) * 5) if restr.get("Speed") else 0
        except (TypeError, ValueError):
            v = 0
        sub = clean_text(r.get("EventSubType"))
        desc = clean_text(r.get("Description") or r.get("Comment") or "")
        if t == "incident" and sub and sub.lower() not in desc.lower():
            desc = clean_text(f"{sub}: {desc}" if desc else sub)
        out.append({
            "id": f"{feed['feedname']}:{r.get('ID') or r.get('SourceId') or hash(tuple(g[0]))}"[:80],
            "t": t,
            "imp": imp,
            "rd": clean_text(r.get("RoadwayName"))[:80],
            "dir": DIRS.get(str(r.get("DirectionOfTravel") or "").strip().lower(), ""),
            "lc": lc,
            "side": side,
            "v": v,
            "s": s,
            "e": e,
            "wk": 0,
            "from": "",
            "to": "",
            "x": desc,
            "src": clean_text(r.get("Organization")) or feed["org"],
            "g": [[round(a, 5), round(b, 5)] for a, b in g],
        })
    return out


def fetch(feed, now, get, **kw):
    """Downloads one state's events (v2 API, else the first version). Never puts the key in errors."""
    t0 = time.time()
    if not feed["key"]:
        raise ValueError("no key in the secret entry")
    last = None
    for url in urls(feed):
        try:
            data = get(url)
        except RuntimeError as e:
            last = str(e)
            if "HTTP 404" in last:
                continue
            raise RuntimeError(last.replace(feed["key"], "KEY"))
        try:
            rows = json.loads(data)
        except ValueError:
            head = re.sub(r"\s+", " ", data[:300].decode("utf-8", "replace"))
            last = f"not JSON ({len(data):,} bytes): {head[:160]}"
            continue
        return read_events(rows, feed, now, **kw), round(time.time() - t0, 1)
    raise RuntimeError((last or "no answer").replace(feed["key"], "KEY"))
