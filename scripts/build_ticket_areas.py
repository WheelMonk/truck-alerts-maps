#!/usr/bin/env python3
"""
Towns and counties whose own police write far more traffic tickets than is normal for their state,
for the app's spoken heavy-ticketing alerts. One small file per state.

Tickets, one full calendar year, by the police department that wrote them (states with real counts only):
  * Virginia: DCJS "Driver Pre-aggregated Dataset" (Appendix U of the yearly Community Policing Act traffic
    stop report): one row per stop. A stop that ended in a citation or summons counts as one ticket.
    Only the agency and the outcome are read, nothing about drivers.
  * New York: NYS DMV "Traffic Tickets Issued: Four Year Window" (data.ny.gov q4hy-kbtf), counted by agency
    and court on their server. One stop can give several tickets.
  * Texas: TCOLE racial profiling reports, one row per agency with its stops by outcome. Exempt agencies make none.
  * Missouri: the Attorney General's Vehicle Stops Report, one table per agency in a PDF (needs pdftotext).
  * Connecticut: CTData's traffic stop repository, one row per stop. Infractions and misdemeanor summonses count.
  * California: DOJ's RIPA stop data, one row per person stopped, in one workbook per county. Traffic stops with a
    citation count. The newest year comes out a year late.
  * Massachusetts: MassDOT's Citation Portal, counted by agency on its server. Civil and criminal citations count,
    warnings and arrests don't.
  * Maryland: the Governor's Office of Crime Prevention and Policy's traffic stop dashboard, counted by agency on
    its server. Stops that ended in a citation count; repair orders and warnings don't.
  * Rhode Island: UConn's yearly traffic stop report, a table with each department's stops and share cited (PDF).
    The reports run years late: 2022 is the newest.
  * Illinois: IDOT's Traffic Stop Study, one page per department (PDFs, read once by read_illinois_report.py into the
    illinois-citations table here). Stops that ended in a citation count.
All but New York and Massachusetts count stops that ended in a ticket. The states' rules and habits differ, so an area is only ever
compared with its own state.

How an area is rated:
  1. Town, village and city police are matched to their Census outline, sheriffs and county police to their
     county, and so are Texas's constables. State police, campus, airport, park and transit police are left out:
     they don't cover one town.
  2. Each area's daily miles driven come from FHWA HPMS, the traffic counts the crash hotspots use (all roads
     but local streets). A county's miles are the whole county's, since its officers may work all of it.
  3. The state's average is all those tickets over all the state's miles. An area is listed when
     (tickets + PRIOR) / (expected + PRIOR) is at least FLAG_X, with at least MIN_TICKETS tickets. PRIOR
     pulls places with very little traffic toward the average.
Per mile driven, not per resident, so a small town on a busy highway isn't listed for its traffic alone.

Writes to --out:
    ticket-areas-<slug>.json.gz   {"format": 1, "region", "name", "year", "counts": "tickets"|"stops",
                                   "source", "areas": [{"id", "name", "kind": "town"|"county", "x",
                                   "tickets", "bbox", "rings": [[lat, lon, ...]]}]}
    ticket-areas-index.json       per state: year, counts, listed areas, agencies that weren't matched; and
                                  "failed", the states whose data couldn't be read (their published file stays)
A county's rings leave out the towns inside it that have their own police (even-odd, so holes work).

    python3 scripts/build_ticket_areas.py --out out --work work [--states virginia,new-york] [--report report.csv]
Needs numpy, shapely and pdftotext (poppler-utils).
"""
import argparse
import collections
import concurrent.futures
import csv
import gzip
import html
import io
import json
import multiprocessing
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_hotspots as hot  # noqa: E402
from build_cell_sites import UA, fetch, read_dbf, read_shp_polygons  # noqa: E402

FLAG_X = 2.0
MIN_TICKETS = 500
PRIOR = 100.0        # tickets
TOLERANCE_DEG = 0.0005  # ~50 m
MAX_MISSING = 0.03   # more than this share of local tickets without an outline fails the build

DCJS_PAGE = "https://www.dcjs.virginia.gov/content/community-policing-reports"
# DCJS files each year's report in new folders, so this address is changed by hand once a year (autumn).
VA_YEAR = 2025
VA_URL = ("https://www.dcjs.virginia.gov/sites/dcjs.virginia.gov/files/publications/research/pedestrian/2026/"
          "Traffic%20Report/Appendix%20U%202026%20Driver%20Pre-aggregated%20Dataset.xlsx")
NY_URL = "https://data.ny.gov/resource/q4hy-kbtf.json"
TCOLE_PAGE = "https://www.tcole.texas.gov/content/racial-profiling-reports"
# So does TCOLE: this one is changed by hand every spring.
TX_YEAR = 2025
TX_URL = "https://www.tcole.texas.gov/document/racial-profiling-public-2.xlsx"
MO_URL = "https://ago.mo.gov/wp-content/uploads/{y}-VSR-Agency-Specific-Reports.pdf"
CT_URL = "https://raw.githubusercontent.com/CT-Data-Collaborative/connecticut-traffic-stops/main/{y}/{y}_All_Departments.csv.zip"
CA_SITE = "https://data-openjustice.doj.ca.gov"

CENSUS = "https://www2.census.gov/geo/tiger/GENZ{y}/shp/cb_{y}_us_{layer}_500k.zip"

# One police department (or several that share a place): where it works and what it wrote.
# kind: "place" (city, town or village of the Census places file), "cousub" (a New York town) or "county".
Agency = collections.namedtuple("Agency", "kind name county tickets")


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# ---------- Virginia ----------

CELL = re.compile(rb'<c (?:[a-z]+="[^"]*" )*?r="([A-Z]+)\d+"[^>]*?(?:/>|>(?:<is><t[^>]*>(.*?)</t></is>|<v>(.*?)</v>)?</c>)', re.S)


def xlsx_records(f, chunk=1 << 22):
    """Rows of a worksheet as {column letters: raw bytes}, read as a stream: DCJS's sheet is 2 GB unzipped."""
    buf = b""
    while True:
        more = f.read(chunk)
        *rows, buf = (buf + more).split(b"</row>")
        for row in rows:
            yield {m[1]: m[2] if m[2] is not None else m[3] or b"" for m in CELL.finditer(row)}
        if not more:
            return


def virginia_stops(path):
    """Counter of (agency, locality type, county or city, outcome), and the calendar years in the file."""
    out, years = collections.Counter(), set()
    with zipfile.ZipFile(path) as z:
        for sheet in sorted(n for n in z.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)):
            with z.open(sheet) as f:
                rows = xlsx_records(f)
                head = {v.decode(): k for k, v in next(rows).items()}  # each sheet has its own header
                cols = [head[c] for c in ("Agency", "LocalityType", "CountyCity", "ActionTaken")]
                year = head["Year"]
                for r in rows:
                    if len(r) > 1:
                        out[tuple(r.get(c, b"") for c in cols)] += 1
                        years.add(r.get(year, b""))
    return ({tuple(html.unescape(v.decode()).replace("\u2019", "'") for v in k): n for k, n in out.items()},
            {int(float(y)) for y in years if y})


VA_NAMES = {"York - Poquoson Sheriff's Office": "York"}


def virginia_agencies(counts):
    """[Agency] from the counts; a citation or summons ("S") is a ticket."""
    out = []
    for (agency, locality, where, action), n in counts.items():
        if action != "S" or locality not in ("CITY", "TOWN", "COUNTY"):
            continue
        if where.lower().endswith(" city") or locality == "CITY":  # independent cities, some coded as towns
            out.append(Agency("place", re.sub(r"\s+city$", "", where, flags=re.I), None, n))
        elif locality == "COUNTY":
            out.append(Agency("county", VA_NAMES.get(agency, re.sub(r"\s+County$", "", where)), None, n))
        else:
            out.append(Agency("place", re.sub(r"\s+Police Department$", "", agency), re.sub(r"\s+County$", "", where), n))
    return out


def virginia(work):
    counts, years = virginia_stops(fetch([VA_URL], os.path.join(work, f"va-stops-{VA_YEAR}.xlsx")))
    if years != {VA_YEAR}:
        raise ValueError(f"Virginia's file covers {years}, not {VA_YEAR}")
    if sum(counts.values()) < 500_000:
        raise ValueError("Virginia's file has too few stops; its columns may have changed")
    return {"year": VA_YEAR, "counts": "stops", "agencies": virginia_agencies(counts),
            "source": f"Virginia DCJS, Community Policing Act traffic stop data, {VA_YEAR}", "url": DCJS_PAGE}


# ---------- New York ----------

# Agencies whose name doesn't say what they cover the usual way ("TOWN OF AMHERST PD").
NY_NAMES = {
    "NEW YORK CITY POLICE DEPARTMENT": ("place", "New York"),
    "BUFFALO POLICE DEPARTMENT": ("place", "Buffalo"),
    "YONKERS PD TRAFFIC DIVISION": ("place", "Yonkers"),
    "CASSADAGA PD": ("place", "Cassadaga"),
    "CITY OF LONG BEACH CTR PD": ("place", "Long Beach"),
    "CITY OF JOHNSON PD": ("place", "Johnson City"),  # a village
    "TOWN OF EAST AURORA PD": ("place", "East Aurora"),  # a village
    "VILLAGE OF ROCKVILLE CENTER PD": ("place", "Rockville Centre"),
    "VILLAGE OF WAPPINGERS FLS PD": ("place", "Wappingers Falls"),
    "VILLAGE OF CLIFTON SPRGS PD": ("place", "Clifton Springs"),
    "VILLAGE OF MT MORRIS PD": ("place", "Mount Morris"),
    "VILLAGE OF LAKEWOOD-BUSTI PD": ("place", "Lakewood"),
    "VILLAGE OF HEAD OF HARBOR PD": ("place", "Head of the Harbor"),
    "VILLAGE OF NISSEQUOQUE PD": ("place", "Nissequogue"),
    "TOWN OF POUNDRIDGE PD": ("cousub", "Pound Ridge"),
    # Really a police district with no outline of its own, bigger than the place it's named for.
    "VILLAGE OF PORT WASHINGTON PD": None,
}


def ny_agency(name):
    """(kind, place name) of a New York agency, or None for state, campus, park and other police."""
    n = re.sub(r"\s+", " ", name).strip().upper()
    if n in NY_NAMES:
        return NY_NAMES[n]
    m = re.fullmatch(r"(VILLAGE|TOWN|CITY) OF (.+?) (?:PD|POLICE DEPT|CONSTABLES|CONSTABULARY)", n)
    if m:
        place = re.sub(r"^MT ", "MOUNT ", m[2])
        return ("cousub" if m[1] == "TOWN" else "place", place.title())
    m = re.fullmatch(r"COUNTY OF (.+?)(?: COUNTY)? (?:PD|SHERIFF)", n)
    return ("county", m[1].title()) if m else None


def court_county(court):
    """"Allegany County, Town of Angelica" -> "Allegany"."""
    m = re.match(r"(.+?) County\b", court or "")
    return m[1] if m else None


def new_york_agencies(rows):
    """[Agency] from {police_agency, court, n} rows. The courts tell towns with the same name apart."""
    tickets, courts = collections.Counter(), collections.defaultdict(collections.Counter)
    for r in rows:
        key = ny_agency(r.get("police_agency") or "")
        if key:
            tickets[key, r["police_agency"]] += int(r["n"])
            if c := court_county(r.get("court")):
                courts[key, r["police_agency"]][c] += int(r["n"])
    return [Agency(k[0][0], k[0][1], courts[k].most_common(1)[0][0] if courts[k] else None, n) for k, n in tickets.items()]


def soda(url, **query):
    url += "?" + urllib.parse.urlencode({"$" + k: v for k, v in query.items()})
    for i in range(5):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=180) as r:
                return json.load(r)
        except Exception as e:  # the server drops some connections
            err = e
            log(f"  retry {i + 1}: {e}")
            time.sleep(5 * (i + 1))
    raise IOError(f"couldn't read {url}: {err}")


def new_york(work):
    months = collections.Counter((r["violation_year"], r["violation_month"])[0] for r in
                                 soda(NY_URL, select="violation_year,violation_month,count(*) as n",
                                      group="violation_year,violation_month", having="n > 50000", limit=1000))
    year = max(int(y) for y, n in months.items() if n == 12)  # the newest full year
    rows = soda(NY_URL, select="police_agency,court,count(*) as n", where=f"violation_year='{year}'",
                group="police_agency,court", limit=200000)
    if sum(int(r["n"]) for r in rows) < 1_000_000:
        raise ValueError("New York's data has too few tickets; its columns may have changed")
    return {"year": year, "counts": "tickets", "agencies": new_york_agencies(rows),
            "source": f"New York State DMV, Traffic Tickets Issued, {year}", "url": "https://data.ny.gov/d/q4hy-kbtf"}


# ---------- Texas ----------

# Departments whose name isn't their city's, and ones that cover no city of their own (None).
TX_NAMES = {
    "SPRING VALLEY POLICE DEPT.": ("place", "Spring Valley Village"),
    "ROSE CITY MARSHAL'S OFFICE": ("place", "Rose City"),
    "CUT & SHOOT POLICE DEPT.": ("place", "Cut and Shoot"),
    "SUNRISE BEACH POLICE DEPT.": ("place", "Sunrise Beach Village"),
    "WEST UNIV. PLACE POLICE DEPT.": ("place", "West University Place"),
    "PECOS POLICE DEPT.": ("place", "Town of Pecos"),
    "LAKEVIEW POLICE DEPT.": None,  # in Harris County, not the town of Lakeview up north
    "MEMORIAL VILLAGES POLICE DEPT.": None,  # three small cities together
    "SAN ANTONIO PARK POLICE": None,
    "TEXAS MEDICAL CENTER POLICE DEPT.": None,
}
TX_NOT_LOCAL = re.compile(r"\b(C?ISD|SCHOOL|UNIV|UNIVERSITY(?! PARK)|COLLEGE(?! STATION)|AIRPORT|RAILROAD|TRANSIT|HOSPITAL|MEDICAL|"
                          r"PORT (?:OF|AUTHORITY)|WATER DIST|DIST|FIRE|PARK RANGER|TRIBE|TEXAS DEPT|TEXAS TECH|TSTC|A ?& ?M|"
                          r"ELM RIDGE|PORT MANSFIELD|WATER SUPPLY|METRO|SEMINARY|TEXAS LUTHERAN)\b")


def texas_agency(name, county):
    """(kind, place, county) of a Texas agency, or None for state, school, airport and other police."""
    n = re.sub(r"\s+", " ", name).strip().upper()
    if n in TX_NAMES:
        return TX_NAMES[n] and (*TX_NAMES[n], county.title())
    if m := re.match(r"(.+?) (?:CO\.|COUNTY) (?:SHERIFF|CONST)", n):  # precinct constables work the county like its sheriff
        return "county", m[1].title(), None
    m = re.match(r"(?:(?:CITY|TOWN|VILLAGE) OF )?(.+?) (?:(?:CITY )?MARSHALL?\b|POLICE\b|D\.P\.S\.|DEPT\. OF PUBLIC SAFETY|PUBLIC SAFETY DEP)", n)
    if not m or TX_NOT_LOCAL.search(n):
        return None
    return "place", m[1].title(), county.title()


def texas_agencies(rows):
    """[Agency] and the years from TCOLE's sheet, whose third row has the column names."""
    rows = ({k: html.unescape(v.decode()).strip() for k, v in r.items()} for r in rows)
    head = next({v: k for k, v in r.items() if v} for r in rows if "Department" in r.values())
    out, years = [], set()
    for r in rows:
        if not r.get(head["Department"]):
            continue
        years.add(int(r[head["YEAR"]]))
        n, stops = (sum(int(float(r.get(head[c]) or 0)) for c in cols) for cols in (("Citation", "Citation and arrest"), ("Total Stops",)))
        key = texas_agency(r[head["Department"]], r[head["County"]])
        if key and not 0 <= n <= stops:  # a few reports have negative or impossible numbers
            log(f"  skipped, impossible numbers: {r[head['Department']]} ({n} of {stops})")
        elif key and n:
            out.append(Agency(*key, n))
    return out, years


def texas(work):
    with zipfile.ZipFile(fetch([TX_URL], os.path.join(work, f"tx-stops-{TX_YEAR}.xlsx"))) as z:
        with z.open("xl/worksheets/sheet1.xml") as f:
            agencies, years = texas_agencies(xlsx_records(f))
    if years != {TX_YEAR}:
        raise ValueError(f"Texas's file covers {years}, not {TX_YEAR}")
    if sum(a.tickets for a in agencies) < 1_000_000:
        raise ValueError("Texas's file has too few citations; its columns may have changed")
    return {"year": TX_YEAR, "counts": "stops", "agencies": agencies,
            "source": f"Texas Commission on Law Enforcement, racial profiling reports, {TX_YEAR}", "url": TCOLE_PAGE}


# ---------- Missouri ----------

def newest(url, path):
    """(year, file) of the newest year published at an address with the year in it."""
    this = time.gmtime().tm_year
    for y in range(this, this - 4, -1):
        try:
            urllib.request.urlopen(urllib.request.Request(url.format(y=y), headers={"User-Agent": UA}, method="HEAD"), timeout=60).close()
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
            continue
        return y, fetch([url.format(y=y)], path.format(y=y))
    raise IOError(f"nothing published at {url}")


MO_NAMES = {
    "UCM Police Dept": None, "UCM-Dept of Public Safety": None,  # a university
    "Country Club Village Police Dept": ("place", "Country Club"),
}
MO_NOT_LOCAL = re.compile(r"\b(Univ|University|College|Schools?|Airport|Railroad|RR|Parks and|Park Rangers|Rangers|State|National|Conservation|Capitol|"
                          r"Cooperative|Railway|Kansas City Ltd|Missouri)\b")


def missouri_agency(name):
    """(kind, place) of a Missouri agency, or None."""
    n = re.sub(r"\s+", " ", name.replace("\u2019", "'")).strip()
    if n in MO_NAMES:
        return MO_NAMES[n]
    if m := re.fullmatch(r"(.+?) Co(?:unty)? (?:Sheriff's|Police) Dept", n):
        return "county", m[1]
    if n != "University City Police Dept" and MO_NOT_LOCAL.search(n):
        return None
    m = re.fullmatch(r"(?:City of )?(.+?)(?:[ -]Dept of Public Safety| Police Dept)?", n)
    return "place", re.sub(r"^(St Louis|Kansas) City$", lambda c: "St Louis" if c[1] == "St Louis" else c[0], m[1])


def missouri_agencies(text):
    """[Agency] and all stops from the report's text: Table 4 of each agency has its stops and citations."""
    out, stops = [], 0
    for m in re.finditer(r"Table 4: Number of Stops by Race for (.+?)\n(.*?)(?=Table 5:)", text, re.S):
        everyone = {k: int(v) for k, v in re.findall(r"^ *(All Stops|Citation) {2,}(\d+)", m[2], re.M)}
        stops += everyone["All Stops"]
        key = missouri_agency(m[1])
        if key and everyone["Citation"]:
            out.append(Agency(*key, None, everyone["Citation"]))
    return out, stops


def missouri(work):
    year, pdf = newest(MO_URL, os.path.join(work, "mo-stops-{y}.pdf"))
    text = subprocess.run(["pdftotext", "-layout", pdf, "-"], check=True, capture_output=True, text=True).stdout
    agencies, stops = missouri_agencies(text)
    if stops < 700_000:
        raise ValueError("Missouri's report has too few stops; its layout may have changed")
    return {"year": year, "counts": "stops", "agencies": agencies,
            "source": f"Missouri Attorney General, Vehicle Stops Report, {year}", "url": "https://ago.mo.gov/get-help/vehicle-stops-report/"}


# ---------- Connecticut ----------

CT_NAMES = {"Groton City": ("place", "Groton"), "Groton Long Point": ("place", "Groton Long Point"), "Groton Town": ("cousub", "Groton"),
            "Winsted": ("cousub", "Winchester"),
            "Willimantic": None}  # a part of the town of Windham with no outline of its own
CT_NOT_LOCAL = re.compile(r"CSP|[A-Z]{4,}|DMV|MTA|Capitol|Tribal|University|Yale|State")


def connecticut_agencies(rows):
    """[Agency] from one row per stop. "I" is an infraction ticket, "M" a misdemeanor summons."""
    tickets = collections.Counter(r["Department Name"] for r in rows if r["InterventionDispositionCode"] in ("I", "M"))
    out = []
    for name, n in tickets.items():
        key = CT_NAMES[name] if name in CT_NAMES else None if CT_NOT_LOCAL.search(name) else ("cousub", name)
        if key:
            out.append(Agency(*key, None, n))
    return out


def connecticut(work):
    year, path = newest(CT_URL, os.path.join(work, "ct-stops-{y}.csv.zip"))
    with zipfile.ZipFile(path) as z, z.open(z.namelist()[0]) as f:
        agencies = connecticut_agencies(csv.DictReader(io.TextIOWrapper(f, "utf-8-sig", errors="replace")))
    if sum(a.tickets for a in agencies) < 50_000:
        raise ValueError("Connecticut's file has too few tickets; its columns may have changed")
    return {"year": year, "counts": "stops", "agencies": agencies,
            "source": f"Connecticut Racial Profiling Prohibition Project and CTData Collaborative, traffic stops, {year}",
            "url": "https://www.ctdata.org/connecticut-traffic-stops-data-download/"}


# ---------- California ----------

CA_COLUMNS = ("AGENCY_NAME", "REASON_FOR_STOP", "ROS_CITATION")
CA_NAMES = {
    "LAPD": ("place", "Los Angeles"),
    "VENTURA PD": ("place", "San Buenaventura (Ventura)"),
    "PASO ROBLES PD": ("place", "El Paso de Robles (Paso Robles)"),
    "S. SAN FRANCISCO PD": ("place", "South San Francisco"),
    "W. SACRAMENTO PD": ("place", "West Sacramento"),
    "CARMEL PD": ("place", "Carmel-by-the-Sea"),
    "MT. SHASTA PD": ("place", "Mount Shasta"),
    "ANGELS CAMP PD": ("place", "Angels"),
    "SONOMA SHERIFF": ("county", "Sonoma"),
    "TRINITY CO SHERIFF": ("county", "Trinity"),
    "CENTRAL MARIN POLICE AUTHORITY": None,  # Corte Madera, Larkspur and San Anselmo together
    # Not incorporated, so no outline: their tickets aren't rated.
    "KENSINGTON PD": None, "BROADMOOR PD": None, "LAKE SHASTINA PD": None, "BEAR VALLEY POLICE DEPT": None,
    "STALLION SPRINGS PD": None,
}
CA_NOT_LOCAL = re.compile(r"\b(COLLG|COLLEGEPD|COLLEGE|COLLEGES|COLL|COL|CCD|CC|JR|UNIV|UNIVERSITY|UC|CSU|ST UNIV|STATE|ACADEMY|USD|UNIF|SCH|SCHOOLS?|SCHL|AIRPORTS?|"
                          r"PARKS|PARK RANGERS|REC|REG|AIRPORT|PORT DISTRICT|LA PORT|HARBOR|HOUSING|BART|WATER|DA|WELFARE?|MARSHAL|TWIN RIVERS)\b")


def california_agency(name):
    """(kind, place) of a California agency, or None."""
    n = re.sub(r"\s+", " ", html.unescape(name)).strip().upper()
    if n in CA_NAMES:
        return CA_NAMES[n]
    if CA_NOT_LOCAL.search(n):
        return None
    if m := re.match(r"(.+?) (?:CO|COUNTY) (?:SO|SD|SHERIFF)\b", n):
        return "county", m[1].title()
    m = re.match(r"(.+?) (?:DISTRICT PD|PD|DPS|POLICE DEP|DEPARTMENT OF PUBLIC S)", n)
    return ("place", m[1].title()) if m else None


def shared_strings(book, want=None):
    """{number: text} of a workbook's shared strings: the wanted ones, or the first few hundred (the header's)."""
    out, i, buf = {}, 0, b""
    with book.open("xl/sharedStrings.xml") as f:
        while more := f.read(1 << 22):
            *items, buf = (buf + more).split(b"</si>")
            for s in items:
                if i in want if want is not None else i < 400:
                    out[i] = html.unescape(b"".join(re.findall(rb"<t[^>]*>(.*?)</t>", s, re.S)).decode())
                i += 1
            if want is None and i >= 400:
                break
    return out


def california_county(job):
    """Counter of (agency, reason for stop, cited) in one county's workbook. Only those three columns are read."""
    path, member = job
    counts = collections.Counter()
    with zipfile.ZipFile(path) as z, z.open(member) as raw, zipfile.ZipFile(raw) as book:
        header = {v: k for k, v in shared_strings(book).items()}
        for sheet in (n for n in book.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)):
            cells, buf = None, b""
            with book.open(sheet) as f:
                while more := f.read(1 << 22):
                    *rows, buf = (buf + more).split(b"</row>")
                    for row in rows:
                        if cells is None:
                            at = {int(v): k for k, v in re.findall(rb'<c r="([A-Z]+)1"[^>]*><v>(\d+)</v>', row)}
                            cells = [re.compile(rb'<c r="' + at[header[c]] + rb'\d+"[^>]*><v>(.*?)</v>') for c in CA_COLUMNS]
                            continue
                        counts[tuple(m[1] if (m := c.search(row)) else b"" for c in cells)] += 1
        names = shared_strings(book, {int(k[0]) for k in counts if k[0]})
    out = collections.Counter()
    for (agency, reason, cited), n in counts.items():
        out[names[int(agency)] if agency else "", reason.decode(), cited.decode()] += n
    return out


def california_agencies(counts):
    """[Agency]: reason 1 is a traffic violation."""
    out = []
    for (agency, reason, cited), n in counts.items():
        key = california_agency(agency) if reason == "1" and cited == "1" else None
        if key:
            out.append(Agency(*key, None, n))
    return out


def california(work):
    listing = CA_SITE + "/jsonapi/file/file?" + urllib.parse.urlencode({
        "filter[filename][operator]": "CONTAINS", "filter[filename][value]": "ripa-stop-data", "sort": "-created", "page[limit]": 50})
    with urllib.request.urlopen(urllib.request.Request(listing, headers={"User-Agent": UA}), timeout=120) as r:
        files = [f["attributes"] for f in json.load(r)["data"]]
    years = {}
    for f in files:  # newest upload first; a year can be uploaded again with corrections
        if m := re.fullmatch(r"ripa-stop-data-(\d{4})\.zip", f["filename"], re.I):
            years.setdefault(int(m[1]), f["uri"]["url"])
    year = max(years)
    path = os.path.join(work, f"ca-stops-{year}.zip")
    if not os.path.exists(path):  # 2 GB: straight to the disk
        with urllib.request.urlopen(urllib.request.Request(CA_SITE + years[year], headers={"User-Agent": UA}), timeout=300) as r:
            with open(path + ".tmp", "wb") as f:
                shutil.copyfileobj(r, f, 1 << 20)
        os.replace(path + ".tmp", path)
    with zipfile.ZipFile(path) as z:  # the biggest first; the Highway Patrol's own files aren't needed
        books = [i.filename for i in sorted(z.infolist(), key=lambda i: -i.file_size) if i.filename.endswith(".xlsx") and "CHP" not in i.filename]
    counts = collections.Counter()
    with multiprocessing.get_context("spawn").Pool() as pool:
        for c in pool.imap_unordered(california_county, [(path, b) for b in books]):
            counts.update(c)
    if len(books) < 58 or sum(counts.values()) < 2_000_000:
        raise ValueError("California's files have too few stops; they may have changed")
    return {"year": year, "counts": "stops", "agencies": california_agencies(counts),
            "source": f"California DOJ OpenJustice, RIPA stop data, {year}", "url": "https://openjustice.doj.ca.gov/data"}


# ---------- Massachusetts ----------

MA_CUBE = "https://reports.crashdata.dot.mass.gov/olap/msmdpump.dll"
MA_QUERY = """<Envelope xmlns="http://schemas.xmlsoap.org/soap/envelope/"><Body><Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
<Command><Statement>SELECT {[Measures].[Citation Count]} ON 0, NON EMPTY [Citation Attributes].[Agency].[Agency].MEMBERS *
[Citation Attributes].[Citation Type].[Citation Type].MEMBERS ON 1 FROM [CITATIONCube] WHERE [Event Date].[Year].[%d]</Statement></Command>
<Properties><PropertyList><Catalog>CitationASDb</Catalog><Format>Tabular</Format></PropertyList></Properties></Execute></Body></Envelope>"""
MA_NAMES = {"Manchester": "Manchester-by-the-Sea", "Mt Washington": "Mount Washington", "N. Attleboro": "North Attleborough", "MBTA": None}
MA_SHORT = {"N.": "North", "E.": "East", "W.": "West", "S.": "South", "Gt.": "Great"}


def massachusetts_agencies(body):
    """[Agency] from the portal's answer: rows of agency, citation type and count."""
    tickets = collections.Counter()
    for row in re.findall(r"<row>(.*?)</row>", body, re.S):
        name, kind, n = (html.unescape(v) for v in re.findall(r">([^<]*)</", row))
        if kind not in ("Civil", "Criminal"):
            continue
        if m := re.match(r"(Boston) Police (?:Area|District|Special)|(.+?) Police Dept\b", name):
            place = m[1] or m[2]
            place = MA_NAMES[place] if place in MA_NAMES else re.sub(r"^\w+\.", lambda s: MA_SHORT.get(s[0], s[0]), place)
            if place:
                tickets[place] += int(n)
    return [Agency("cousub", name, None, n) for name, n in tickets.items()]


def massachusetts(work):
    year = time.gmtime().tm_year - 1
    request = urllib.request.Request(MA_CUBE, (MA_QUERY % year).encode(), {"Content-Type": "text/xml", "User-Agent": UA})
    with urllib.request.urlopen(request, timeout=180) as r:
        agencies = massachusetts_agencies(r.read().decode())
    if sum(a.tickets for a in agencies) < 80_000:
        raise ValueError("Massachusetts's portal gave too few citations; it may have changed")
    return {"year": year, "counts": "tickets", "agencies": agencies,
            "source": f"Massachusetts DOT and Registry of Motor Vehicles, Citation Portal, {year}",
            "url": "https://drivercitationdata.dot.mass.gov/cdp/home"}


# ---------- Maryland ----------

MD_SITE = "https://wabi-us-gov-virginia-api.analysis.usgovcloudapi.net"
MD_REPORT = "3d9d8e94-5d7a-43b5-a4ad-eaccb5f24b02"  # the public dashboard's number, from its link on gocpp.maryland.gov
MD_NOT_LOCAL = re.compile(r"College|Universit(?!y Park)|State|Environmental|Transportation|Transit|Capital Park|Natural Resources|Fort Meade|Baltimore City Sheriff")


def maryland_query(model, select, where):
    """Rows of the dashboard's stops table: a column and its number of stops, which it hides when under 5."""
    def field(kind, name):
        return {kind: {"Expression": {"SourceRef": {"Source": "m"}}, "Property": name}}
    fields = [{**field("Column", select), "Name": "a"}, {**field("Measure", "Total Stops Suppressed 1"), "Name": "b"}]
    where = [{"Condition": {"In": {"Expressions": [field("Column", k)], "Values": [[{"Literal": {"Value": v}}]]}}} for k, v in where]
    query = {"Version": 2, "From": [{"Name": "m", "Entity": "Master Traffic", "Type": 0}], "Select": fields, "Where": where}
    binding = {"Primary": {"Groupings": [{"Projections": [0, 1]}]}, "DataReduction": {"DataVolume": 3, "Primary": {"Top": {"Count": 1000}}}, "Version": 1}
    body = {"version": "1.0.0", "cancelQueries": [], "modelId": model, "queries": [
        {"QueryId": "", "Query": {"Commands": [{"SemanticQueryDataShapeCommand": {"Query": query, "Binding": binding}}]}}]}
    return maryland_rows(maryland_get("/public/reports/querydata?synchronous=true", body))


def maryland_get(path, body=None):
    headers = {"X-PowerBI-ResourceKey": MD_REPORT, "Content-Type": "application/json", "User-Agent": UA}
    with urllib.request.urlopen(urllib.request.Request(MD_SITE + path, body and json.dumps(body).encode(), headers), timeout=120) as r:
        body = r.read()
    return json.loads(gzip.decompress(body) if body[:2] == b"\x1f\x8b" else body)  # packed even when not asked for


def maryland_rows(answer):
    """[(label, stops)]: labels are numbers into a dictionary, and values that repeat the row above are left out."""
    data = answer["results"][0]["result"]["data"]["dsr"]["DS"][0]
    words, out, last, columns = data.get("ValueDicts", {}), [], [None, None], None
    for row in data["PH"][0]["DM0"]:
        columns, values, now = row.get("S", columns), list(row.get("C", [])), []
        for i, column in enumerate(columns):
            if row.get("R", 0) >> i & 1:
                now.append(last[i])
            elif row.get("\u00d8", 0) >> i & 1:
                now.append(None)
            else:
                v = values.pop(0)
                now.append(words[column["DN"]][v] if "DN" in column and isinstance(v, int) else v)
        last = now
        out.append((now[0], int(m[1]) if (m := re.fullmatch(r"(\d+)L?", str(now[1]))) else 0))
    return out


def maryland_agency(name):
    """(kind, place) of a Maryland agency, or None. Baltimore's city police and county police are two places."""
    if name == "Baltimore Police Department":
        return "place", "Baltimore"
    if name in ("Crofton Police Department", "Ocean Pines Police Department") or MD_NOT_LOCAL.search(name):
        return None  # the first two aren't incorporated
    if m := re.fullmatch(r"(.+?) County (?:Sheriff's Office|Police Department)", name):
        return "county", m[1]
    m = re.fullmatch(r"(.+?) Police Depar?tment", name)
    return ("place", m[1]) if m else None


def maryland(work):
    model = maryland_get(f"/public/reports/{MD_REPORT}/modelsAndExploration?preferReadOnlySession=true")["models"][0]["id"]
    year = max(y for y, n in maryland_query(model, "Year", []) if y < time.gmtime().tm_year)
    rows = maryland_query(model, "Agency Revised", [("Year", f"{year}L"), ("Stop Outcome Revised", "'Citation'")])
    agencies = [Agency(*key, None, n) for name, n in rows if n and (key := maryland_agency(name))]
    if sum(a.tickets for a in agencies) < 50_000:
        raise ValueError("Maryland's dashboard gave too few citations; it may have changed")
    return {"year": year, "counts": "stops", "agencies": agencies,
            "source": f"Maryland Governor's Office of Crime Prevention and Policy, traffic stop data dashboard, {year}",
            "url": "https://gocpp.maryland.gov/"}


# ---------- Rhode Island ----------

# The newest report: check https://imrp.dpp.uconn.edu/publication/ once a year.
RI_YEAR = 2022
RI_URL = ("https://imrp-dpp.media.uconn.edu/wp-content/uploads/sites/3351/2025/05/"
          "2022-Rhode-Island-Traffic-Stop-Report-May-2025.pdf")


def rhode_island_agencies(text):
    """[Agency] from Table B.3: each department's stops and the share that ended in a citation."""
    table = text[text.rindex("Table B.3: Outcome of Stop"):text.rindex("Table B.4:")]
    out = []
    for name, stops, share in re.findall(r"^ *(\S.*?) {2,}([\d,]+) +([\d.]+)%", table, re.M):
        if not re.match(r"State of|RISP|Univ", name):
            out.append(Agency("cousub", name, None, round(int(stops.replace(",", "")) * float(share) / 100)))
    return out


def rhode_island(work):
    pdf = fetch([RI_URL], os.path.join(work, f"ri-stops-{RI_YEAR}.pdf"))
    agencies = rhode_island_agencies(subprocess.run(["pdftotext", "-layout", pdf, "-"], check=True, capture_output=True, text=True).stdout)
    if len(agencies) != 36:
        raise ValueError(f"Rhode Island's report has {len(agencies)} departments, not 36")
    return {"year": RI_YEAR, "counts": "stops", "agencies": agencies,
            "source": f"University of Connecticut IMRP, Rhode Island Traffic Stop Report, {RI_YEAR}",
            "url": "https://imrp.dpp.uconn.edu/publication/"}


# ---------- Illinois ----------

# The state's site refuses automated downloads, so a person downloads each year's report and read_illinois_report.py
# turns it into the table next to this script. Check https://idot.illinois.gov once a year.
IL_YEAR = 2023
IL_NOT_LOCAL = re.compile(r"ILLINOIS |UNIVERSITY|COLLEGE|SCHOOL|PARK DISTRICT|FOREST PRESERVE|CONSERVATION|RAIL|AIRPORT|TRANSIT|METRA|"
                          r"AMTRAK|INSTITUTE|HOSPITAL|MEDICAL|SECRETARY OF STATE|PORT DISTRICT|CAMPUS|TASK FORCE|RECLAMATION|NARCOTICS")
IL_NAMES = {"SOUTH ROXANNA POLICE": ("place", "South Roxana"), "NORTH UTICA-UTICA POLICE": ("place", "North Utica")}


def illinois_agency(name):
    """(kind, place) of an Illinois department, or None."""
    if name in IL_NAMES:
        return IL_NAMES[name]
    if IL_NOT_LOCAL.search(name):
        return None
    if m := re.fullmatch(r"(.+?) COUNTY (?:SHERIFF|POLICE).*", name):
        return "county", m[1]
    return "place", re.sub(r" (?:POLICE(?: DEPARTMENT)?|DEPT\. OF PUBLIC SAFETY|PUBLIC SAFETY.*)$", "", name)


def illinois_agencies(rows):
    """[Agency]. Departments with a ticket at 95% of their stops or more are left out: of those with
    100 stops or more, 52 say so and 34 of them say 100%, against 18 between 80% and 95%, so they likely don't report the stops and warnings apart from tickets."""
    return [Agency(*key, None, int(r["citations"])) for r in rows
            if 0 < int(r["citations"] or 0) < 0.95 * int(r["stops"]) and (key := illinois_agency(r["department"]))]


def illinois(work):
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), f"illinois-citations-{IL_YEAR}.csv"), newline="") as f:
        agencies = illinois_agencies(csv.DictReader(f))
    return {"year": IL_YEAR, "counts": "stops", "agencies": agencies,
            "source": f"Illinois Department of Transportation, Traffic Stop Study, {IL_YEAR}", "url": "https://idot.illinois.gov/"}


STATES = {"virginia": (51, virginia), "new-york": (36, new_york), "texas": (48, texas), "missouri": (29, missouri),
          "connecticut": (9, connecticut), "california": (6, california),
          "massachusetts": (25, massachusetts), "maryland": (24, maryland), "rhode-island": (44, rhode_island),
          "illinois": (17, illinois)}
NEW_ENGLAND = ("25", "44")  # the cities are county subdivisions too, next to the towns


# ---------- outlines ----------

def load(layer, work):
    urls = [CENSUS.format(y=y, layer=layer) for y in (2025, 2024)]
    with zipfile.ZipFile(fetch(urls, os.path.join(work, f"census-{layer}.zip"))) as z:
        shp = next(n for n in z.namelist() if n.endswith(".shp"))
        return list(zip(read_dbf(z.read(shp[:-4] + ".dbf")), read_shp_polygons(z.read(shp))))


def polygon(rings):
    """Shapefile rings (holes included) as one shape."""
    import shapely
    out = shapely.Polygon()
    for r in sorted((shapely.make_valid(shapely.Polygon(r)) for r in rings if len(r) >= 4), key=lambda p: -p.area):
        out = out.symmetric_difference(r)
    return out


def plain(name):
    return re.sub(r"[^a-z]", "", re.sub(r"\b(saint|st)\b\.?", "st", name.lower()))


class Outlines:
    """A state's incorporated places, county subdivisions and counties, by name."""

    def __init__(self, fips, layers):
        self.counties, self.places, self.cousubs, self.shapes = {}, collections.defaultdict(list), {}, {}
        for rec, rings in layers["county"]:
            if rec["STATEFP"] == fips and rec["LSAD"] == "06":  # Virginia's independent cities are places here
                self.counties[plain(rec["NAME"])] = (rec["NAME"], rings)
        for rec, rings in layers["place"]:
            if rec["STATEFP"] == fips and rec["LSAD"] != "57":  # not census-designated places
                self.places[plain(rec["NAME"])].append((rec["NAME"], rings))
        for rec, rings in layers["cousub"]:
            if rec["STATEFP"] == fips and (rec["LSAD"] == "43" or rec["LSAD"] == "25" and fips in NEW_ENGLAND):  # towns
                name = rec["NAME"].removesuffix(" Town") if rec["LSAD"] == "25" else rec["NAME"]  # "Barnstable Town city"
                self.cousubs[plain(name), plain(rec["NAMELSADCO"].removesuffix(" County"))] = (name, rings)

    def shape(self, kind, name, rings):
        key = (kind, name, tuple(rings[0][0]))
        if key not in self.shapes:
            self.shapes[key] = polygon(rings)
        return self.shapes[key]

    def find(self, a):
        """(kind, display name, shape) for an agency, or None."""
        n, county = plain(a.name), plain(a.county or "")
        if a.kind == "county":
            hits = [self.counties[n]] if n in self.counties else []
        elif a.kind == "place":
            hits = self.places.get(n, [])
        else:
            hits = [self.cousubs[n, county]] if (n, county) in self.cousubs else [v for k, v in self.cousubs.items() if k[0] == n]
        if len(hits) > 1:  # Ladue and La Due, Missouri
            hits = [h for h in hits if h[0].lower() == a.name.lower()] or hits
        if len(hits) > 1 and county in self.counties:
            home = self.shape("county", *self.counties[county])
            hits = [h for h in hits if self.shape(a.kind, *h).representative_point().within(home)]
        if len(hits) != 1:
            return None
        return a.kind, hits[0][0], self.shape(a.kind, *hits[0])


# ---------- rating ----------

def daily_miles(rows):
    """Points on the road with the daily miles driven around them, from raw HPMS rows."""
    lons, lats, miles = [], [], []
    for r in rows:
        line = r.get("line") or {}
        parts = [line.get("coordinates")] if line.get("type") == "LineString" else line.get("coordinates") or []
        pts = [p for part in parts if part for p in part]
        v = float(r.get("aadt") or 0) * float(r.get("sectionlength") or 0)
        if not pts or v <= 0:
            continue
        # Most sections are a tenth of a mile; a long one is shared out over its points.
        step = pts if len(pts) < 20 else pts[::len(pts) // 10]
        for p in step:
            lons.append(p[0]), lats.append(p[1]), miles.append(v / len(step))
    return lons, lats, miles


def rate(agencies, outlines, roads):
    """([area dicts, listed or not], state average in tickets per million miles, [(unmatched agency)])."""
    import numpy as np
    import shapely
    lons, lats, miles = (np.asarray(v, dtype=float) for v in roads)
    points = shapely.points(lons, lats)
    tree = shapely.STRtree(points)
    areas, missing = {}, []
    for a in agencies:
        hit = outlines.find(a)
        if hit is None:
            missing.append(a)
            continue
        kind, name, shape = hit
        spot = shape.representative_point()
        area = areas.setdefault((kind == "county", name, round(spot.x, 3), round(spot.y, 3)),
                                {"kind": "county" if kind == "county" else "town", "name": name, "shape": shape, "tickets": 0})
        area["tickets"] += a.tickets
    average = sum(a["tickets"] for a in areas.values()) / (miles.sum() * 365)
    towns = [a["shape"] for a in areas.values() if a["kind"] == "town"]
    for a in areas.values():
        a["miles"] = float(miles[tree.query(a["shape"], predicate="contains")].sum())
        expected = a["miles"] * 365 * average
        a["x"] = (a["tickets"] + PRIOR) / (expected + PRIOR)
        a["listed"] = a["miles"] > 0 and a["tickets"] >= MIN_TICKETS and a["x"] >= FLAG_X
    # On the map a place belongs to its own police, so towns are cut out of counties, and villages out of towns.
    index = shapely.STRtree(towns)
    for a in areas.values():
        if a["listed"]:
            inner = [towns[i] for i in index.query(a["shape"], predicate="intersects")
                     if towns[i] is not a["shape"] and towns[i].area < a["shape"].area]
            a["outline"] = a["shape"].difference(shapely.union_all(inner)) if inner else a["shape"]
    return list(areas.values()), average * 1e6, missing


def rings_of(shape):
    """[[lat, lon, ...], ...] simplified to about 50 m, tiny slivers dropped."""
    out = []
    for p in getattr(shape.simplify(TOLERANCE_DEG), "geoms", None) or [shape.simplify(TOLERANCE_DEG)]:
        if p.geom_type != "Polygon" or p.area < 1e-5:  # about a tenth of a square km
            continue
        out += [[round(v, 4) for x, y in r.coords for v in (y, x)] for r in (p.exterior, *p.interiors)]
    return out


def document(slug, name, data, areas):
    listed = []
    for a in sorted((a for a in areas if a["listed"]), key=lambda a: -a["x"]):
        rings = rings_of(a["outline"])
        if not rings:
            continue
        lats, lons = [v for r in rings for v in r[::2]], [v for r in rings for v in r[1::2]]
        label = f"{a['name']} County" if a["kind"] == "county" else a["name"]
        listed.append({"id": f"{slug}-{a['kind']}-{plain(a['name'])}-{round(min(lats) * 100)}", "name": label,
                       "kind": a["kind"], "x": round(a["x"], 1), "tickets": a["tickets"], "bbox": [min(lats), min(lons), max(lats), max(lons)], "rings": rings})
    return {"format": 1, "region": slug, "name": name, "year": data["year"], "counts": data["counts"],
            "source": data["source"], "url": data["url"],
            "rule": f"local police with at least {FLAG_X:g} times the state's average tickets per mile driven, and {MIN_TICKETS} tickets",
            "areas": listed}


def build_state(slug, data, roads, layers, out, index):
    """Writes a state's file, adds it to the index and returns its rows for the report."""
    code, name = STATES[slug][0], hot.FIPS[STATES[slug][0]][0]
    areas, average, missing = rate(data["agencies"], Outlines(f"{code:02d}", layers), daily_miles(roads))
    local, lost = sum(a.tickets for a in data["agencies"]), sum(a.tickets for a in missing)
    names = sorted(f"{a.kind} {a.name} ({a.county}): {a.tickets}" for a in missing)
    if lost > MAX_MISSING * local:
        raise ValueError(f"too many tickets without an outline: {names}")
    doc = document(slug, name, data, areas)
    body = gzip.compress(json.dumps(doc, separators=(",", ":")).encode(), mtime=0)
    with open(os.path.join(out, f"ticket-areas-{slug}.json.gz"), "wb") as f:
        f.write(body)
    index[slug] = {"year": data["year"], "counts": data["counts"], "local_tickets": local, "areas": len(areas),
                   "listed": len(doc["areas"]), "per_million_miles": round(average, 1), "bytes": len(body), "missing": names}
    log(f"{name} {data['year']}: {len(doc['areas'])} of {len(areas)} areas listed, {len(body) >> 10} KB; "
        f"{lost} of {local} tickets without an outline")
    return [{"state": slug, **{k: a[k] for k in ("name", "kind", "tickets", "miles", "x", "listed")}} for a in areas]


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--states", default="all", help="all, or slugs separated by commas")
    p.add_argument("--out", default="out")
    p.add_argument("--work", default="work")
    p.add_argument("--report", help="also write every area's figures, listed or not, to this CSV file")
    args = p.parse_args()
    os.makedirs(args.out, exist_ok=True)
    os.makedirs(args.work, exist_ok=True)
    want = list(STATES) if args.states == "all" else args.states.split(",")

    layers = {k: load(k, args.work) for k in ("place", "cousub", "county")}
    index, report, failed = {}, [], []
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        roads = {s: pool.submit(hot.fetch_sections, STATES[s][0], args.work) for s in want}
        tickets = {s: pool.submit(STATES[s][1], args.work) for s in want}
        for slug in want:
            try:
                rows = build_state(slug, tickets[slug].result(), roads[slug].result(), layers, args.out, index)
            except Exception as e:
                log(f"{slug}: FAILED, keeping what's published ({type(e).__name__}: {e})")
                failed.append(slug)
                continue
            report += rows
    with open(os.path.join(args.out, "ticket-areas-index.json"), "w") as f:
        json.dump({"states": index, "failed": failed}, f, indent=1)
    if args.report:
        with open(args.report, "w", newline="") as f:
            w = csv.DictWriter(f, ["state", "name", "kind", "tickets", "miles", "x", "listed"])
            w.writeheader()
            w.writerows({k: round(v, 2) if isinstance(v, float) else v for k, v in r.items()} for r in sorted(report, key=lambda r: -r["x"]))
    if len(failed) == len(want):
        sys.exit(1)


if __name__ == "__main__":
    main()
