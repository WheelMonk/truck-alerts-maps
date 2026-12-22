"""Reads crashes, closures and road work from a state's CARS hub (the North American Hub FEU-g
feed), for build_roadwork.py. Nebraska for now; Iowa, Indiana, Kansas and Minnesota run the same
hub and would only need their own login.

The hub publishes one XML file per data type, rewritten every 30-60 s, behind HTTP Basic sign-in
(realm "Hub"). The login comes from a repository secret per state, CARS_<ST>_LOGIN, holding
"username:password". It is sent only to the https hub address below, never logged.

Format (Hub FEU-g ICD, ne.carsprogram.org/hub/Hub FEU-g ICD - Third Party.pdf):
  <FEUMessages> <full-event-update> event-reference/event-id, event-indicators/event-indicator/status
  ("ended"), headline/headline/<category>phrase</category>, details/detail: descriptions
  (phrases, lanes: lanes-total-original / lanes-total-affected / lanes-impact-type,
  additional-text/description), locations/location/location-on-link: route-designator,
  link-direction, primary-location / secondary-location geo-location (micro-degrees),
  times: start-time, valid-period/end-time (date YYYYMMDD, time HHMMSS, utc-offset).
Kept: headline category incident / obstruction / disaster -> "incident", closure -> "closure",
roadwork -> "work-zone". Weather, winter driving and restriction messages are left out.
"""
import base64
import collections
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

HUBS = {
    "nebraska": ("NE", "https://ne.carsprogram.org/hub/", "Nebraska 511"),
}
FEED_FILES = ["data/feu-g.xml", "data/FEU-g.xml", "data/feug.xml"]
CATEGORY = {"incident": "incident", "obstruction": "incident", "disaster": "incident",
            "closure": "closure", "roadwork": "work-zone"}


def feeds():
    """One feed per state whose CARS_<ST>_LOGIN secret is set."""
    out = []
    for slug, (st, base, org) in HUBS.items():
        login = os.environ.get(f"CARS_{st}_LOGIN", "").strip()
        if not login:
            continue
        out.append({"feedname": f"cars-{st.lower()}", "state": slug, "org": org, "url": base, "base": base,
                    "version": "feu-g", "kind": "cars", "login": login, "secret": f"CARS_{st}_LOGIN"})
    return out


def local(tag):
    return tag.rsplit("}", 1)[-1]


def kids(el, name):
    return [c for c in el if local(c.tag) == name]


def first(el, *path):
    """First element down a path of local names (namespaces ignored)."""
    for name in path:
        if el is None:
            return None
        el = next((c for c in el if local(c.tag) == name), None)
    return el


def find_all(el, name):
    return [c for c in el.iter() if local(c.tag) == name]


def txt(el):
    return (el.text or "").strip() if el is not None else ""


def when(el):
    """<start-time><date>20261222</date><time>174500</time><utc-offset>-0600</utc-offset></start-time>"""
    if el is None:
        return 0
    d, t, off = txt(first(el, "date")), txt(first(el, "time")), txt(first(el, "utc-offset"))
    if not re.fullmatch(r"\d{8}", d):
        return 0
    t = (t + "000000")[:6] if re.fullmatch(r"\d{2,6}", t or "") else "000000"
    tz = timezone.utc
    m = re.fullmatch(r"([+-])(\d{2}):?(\d{2})", off)
    if m:
        delta = timedelta(hours=int(m.group(2)), minutes=int(m.group(3)))
        tz = timezone(delta if m.group(1) == "+" else -delta)
    try:
        return int(datetime.strptime(d + t, "%Y%m%d%H%M%S").replace(tzinfo=tz).timestamp())
    except ValueError:
        return 0


def point(loc):
    g = first(loc, "geo-location")
    try:
        lat, lon = int(txt(first(g, "latitude"))) / 1e6, int(txt(first(g, "longitude"))) / 1e6
    except (TypeError, ValueError):
        return None
    return (lat, lon) if lat and lon else None


DIRS = {"both directions": "b", "northbound": "n", "southbound": "s", "eastbound": "e", "westbound": "w",
        "north": "n", "south": "s", "east": "e", "west": "w"}


OPPOSITE = {"n": "s", "s": "n", "e": "w", "w": "e"}


def direction(link):
    """"positive direction" is the way mile points grow; link-alignment gives its compass letter."""
    d = txt(first(link, "link-direction")).lower().replace("-", " ")
    align = txt(first(link, "link-alignment"))[:1].lower()
    if d == "positive direction" and align in OPPOSITE:
        return align
    if d == "negative direction" and align in OPPOSITE:
        return OPPOSITE[align]
    return DIRS.get(d, "")


def read_events(data, feed, now, simplify, clean_text, lookahead_days):
    root = ET.fromstring(data)
    msgs = [m for m in root.iter() if local(m.tag) == "full-event-update"]
    if os.environ.get("ROADWORK_511_DEBUG"):
        describe(msgs, feed["feedname"])
    out = []
    for m in msgs:
        status = " ".join(txt(s).lower() for s in find_all(first(m, "event-indicators") or m, "status"))
        if "ended" in status or "cancel" in status:
            continue
        head = first(m, "headline", "headline")
        cats = [(local(c.tag), txt(c)) for c in head] if head is not None else []
        t = next((CATEGORY[c] for c, _ in cats if c in CATEGORY), None)
        if not t:
            continue
        phrase = "; ".join(p for _, p in cats if p).replace("-", " ")
        detail = first(m, "details", "detail")
        if detail is None:
            continue
        link = next(iter(find_all(detail, "location-on-link")), None)
        if link is None:
            continue
        pts = [p for p in (point(first(link, "primary-location")), point(first(link, "secondary-location"))) if p]
        if len(pts) == 2 and pts[0] == pts[1]:
            pts = pts[:1]
        g = simplify(pts)
        if not g:
            continue
        times = first(detail, "times")
        s = when(first(times, "start-time")) if times is not None else 0
        e = when(first(times, "valid-period", "end-time")) if times is not None else 0
        if not e and times is not None:  # duration in minutes from the later of update and start time
            try:
                base = max(s, when(first(times, "update-time")))
                e = base + int(txt(first(times, "valid-period", "duration"))) * 60 if base else 0
            except ValueError:
                e = 0
        if e and e < now - 3600:
            continue
        if s and s > now + lookahead_days * 86400:
            continue
        # Lanes: the first lane block that says how many are affected.
        imp, lc = "unknown", 0
        for lane in find_all(detail, "lane"):
            try:
                total = int(txt(first(lane, "lanes-total-original")) or 0)
                hit = int(txt(first(lane, "lanes-total-affected")) or 0)
            except ValueError:
                continue
            kind = txt(first(lane, "lanes-impact-type")).lower()
            if hit and (not kind or "clos" in kind or "block" in kind):
                imp, lc = ("closed", 0) if total and hit >= total else ("some-closed", hit)
                break
        words = phrase.lower()
        if imp == "unknown":
            if re.search(r"road closed|closed to (all )?traffic|bridge closed|all lanes (closed|blocked)|road blocked", words):
                imp = "closed"
            elif re.search(r"lanes? (closed|blocked)|lane closure", words):
                imp = "some-closed"
            elif re.search(r"one lane|alternating|flagg", words):
                imp = "alternating"
        extra = " ".join(txt(d) for d in find_all(detail, "additional-text") for d in find_all(d, "description"))
        ref = first(m, "event-reference", "event-id")
        out.append({
            "id": f"{feed['feedname']}:{txt(ref) or len(out)}"[:80],
            "t": t, "imp": imp,
            "rd": clean_text(txt(first(link, "route-designator")))[:80],
            "dir": direction(link),
            "lc": lc, "side": "", "v": 0, "s": s, "e": e, "wk": 0, "from": "", "to": "",
            "x": clean_text(" - ".join(x for x in (phrase[:1].upper() + phrase[1:] if phrase else "", extra) if x)),
            "src": feed["org"],
            "g": [[round(a, 5), round(b, 5)] for a, b in g],
        })
    return out


def describe(msgs, name):
    """Test builds: which categories, statuses and directions the hub uses (no login, no content)."""
    C = collections.Counter
    print(f"{name}: {len(msgs)} messages", file=sys.stderr)
    head = C(local(c.tag) for m in msgs for h in [first(m, "headline", "headline")] if h is not None for c in h)
    print(f"  headline categories: {head.most_common(15)}", file=sys.stderr)
    print(f"  status: {C(txt(s) for m in msgs for s in find_all(m, 'status')).most_common(8)}", file=sys.stderr)
    print(f"  link-direction: {C(txt(s) for m in msgs for s in find_all(m, 'link-direction')).most_common(8)}", file=sys.stderr)
    print(f"  lanes-impact-type: {C(txt(s) for m in msgs for s in find_all(m, 'lanes-impact-type')).most_common(8)}", file=sys.stderr)
    if msgs:
        print(f"  first message tags: {sorted(set(local(e.tag) for e in msgs[0].iter()))[:60]}", file=sys.stderr)


def fetch(feed, now, get, **kw):
    t0 = time.time()
    auth = {"Authorization": "Basic " + base64.b64encode(feed["login"].encode()).decode()}
    names, last = list(FEED_FILES), None
    try:  # the hub's own page lists the feed files this login may read
        page = get(feed["base"] + "index.jsf", headers=auth, tries=1).decode("utf-8", "replace")
        found = re.findall(r"""(?:href|src)=["']([^"']*fe?u-?g[^"']*\.xml[^"']*)["']""", page, re.I)
        names = [n.split(feed["base"])[-1].lstrip("/").replace("hub/", "", 1) for n in found] + names
    except Exception as e:  # noqa: BLE001
        last = f"index page: {e}"
    for name in dict.fromkeys(names):
        try:
            data = get(feed["base"] + name, headers=auth)
        except RuntimeError as e:
            last = f"{name}: {e}"
            if "401" in str(e) or "403" in str(e):
                raise RuntimeError(f"sign-in refused ({e}); check the {feed['secret']} secret") from None
            continue
        if not data.lstrip().startswith(b"<"):
            last = f"{name}: not XML"
            continue
        return read_events(data, feed, now, **kw), round(time.time() - t0, 1)
    raise RuntimeError(last or "no FEU-g file found")
