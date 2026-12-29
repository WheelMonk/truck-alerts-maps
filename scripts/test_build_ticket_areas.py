#!/usr/bin/env python3
"""Quick checks of build_ticket_areas.py on made-up data (no downloads). Needs numpy and shapely."""
import gzip
import io
import json
import os
import tempfile
import zipfile

import build_ticket_areas as b
import read_illinois_report as il


def box(lon, lat, size):
    return [[(lon, lat), (lon, lat + size), (lon + size, lat + size), (lon + size, lat), (lon, lat)]]


# ---- Virginia's spreadsheet, across two sheets with their own headers
def sheet(rows):
    def cell(col, v):
        return f'<c r="{col}1"><v>{v}</v></c>' if isinstance(v, int) else f'<c r="{col}1" t="inlineStr"><is><t>{v}</t></is></c>'
    body = "".join(f'<row r="1">{"".join(cell(c, v) for c, v in zip("ABCDE", r))}</row>' for r in rows)
    return f'<?xml version="1.0"?><worksheet><sheetData>{body}</sheetData></worksheet>'


head = ["Agency", "LocalityType", "CountyCity", "Year", "ActionTaken"]
with tempfile.TemporaryDirectory() as d:
    path = os.path.join(d, "va.xlsx")
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("xl/worksheets/sheet1.xml", sheet([head, ["Exmore Police Department", "TOWN", "Northampton County", 2025, "S"],
                                                     ["Exmore Police Department", "TOWN", "Northampton County", 2025, "W"]]))
        z.writestr("xl/worksheets/sheet2.xml", sheet([head, ["Scott County Sheriff\u2019s Office", "COUNTY", "Scott County", 2025, "S"]]))
    counts, years = b.virginia_stops(path)
assert years == {2025} and sum(counts.values()) == 3, (counts, years)
assert sorted(b.virginia_agencies(counts)) == [b.Agency("county", "Scott", None, 1), b.Agency("place", "Exmore", "Northampton", 1)]

va = b.virginia_agencies({("Manassas Park Police Department", "TOWN", "Manassas Park city", "S"): 5,
                          ("York - Poquoson Sheriff's Office", "COUNTY", "York County", "S"): 6,
                          ("VSP Division 5", "STATE", "Virginia State Police D5", "S"): 7,
                          ("VCU Police Department", "SCHOOL", "Richmond city", "S"): 8,
                          ("Emporia Police Department", "CITY", "Emporia city", "W"): 9})
assert va == [b.Agency("place", "Manassas Park", None, 5), b.Agency("county", "York", None, 6)], va

# ---- New York's agency names
for name, want in {"VILLAGE OF HEMPSTEAD  PD": ("place", "Hempstead"), "village of brookville pd": ("place", "Brookville"),
                   "TOWN OF MT PLEASANT  PD": ("cousub", "Mount Pleasant"), "CITY OF ALBANY PD": ("place", "Albany"),
                   "COUNTY OF CORTLAND COUNTY SHERIFF": ("county", "Cortland"), "COUNTY OF SUFFOLK  PD": ("county", "Suffolk"),
                   "NEW YORK CITY POLICE DEPARTMENT": ("place", "New York"), "MIDDLETOWN STATE POLICE": None,
                   "COUNTY OF SUFFOLK  PARK POLICE": None, "SUNY AT BUFFALO": None, "VILLAGE OF PORT WASHINGTON  PD": None}.items():
    assert b.ny_agency(name) == want, (name, b.ny_agency(name))
ny = b.new_york_agencies([{"police_agency": "TOWN OF CHESTER PD", "court": "Orange County, Town of Chester", "n": "9"},
                          {"police_agency": "TOWN OF CHESTER PD", "court": "Warren County, Town of X", "n": "1"},
                          {"police_agency": "SIDNEY STATE POLICE", "court": "Delaware County", "n": "50"}])
assert ny == [b.Agency("cousub", "Chester", "Orange", 10)], ny

# ---- Texas: cells with the address last, a title row first
def tx_row(cells):
    return "<row>" + "".join(f'<c s="8" t="inlineStr" r="{c}3"><is><t xml:space="preserve">{v}</t></is></c>' for c, v in cells.items()) + "</row>"


tx_head = {"E": "YEAR", "I": "Department", "K": "County", "M": "Total Stops", "O": "Citation", "Q": "Citation and arrest"}
tx = [dict(zip(tx_head, v)) for v in (("2025", "CUT &amp; SHOOT POLICE DEPT.", "MONTGOMERY", "50", "30", "1"),
                                      ("2025", "HARRIS CO. CONST. PCT. 4", "HARRIS", "90", "80", "0"),
                                      ("2025", "HOLIDAY LAKES POLICE DEPT.", "BRAZORIA", "-437", "-240", "0"),
                                      ("2025", "TEXAS DEPT. OF PUBLIC SAFETY ", "TRAVIS", "9", "9", "0"))]
xml = "<sheetData>" + "".join(map(tx_row, [{"A": "Racial profiling"}, tx_head, *tx])) + "</sheetData>"
agencies, years = b.texas_agencies(b.xlsx_records(io.BytesIO(xml.encode())))
assert years == {2025}
assert agencies == [b.Agency("place", "Cut and Shoot", "Montgomery", 31), b.Agency("county", "Harris", None, 80)], agencies
for name, want in {"COLLEGE STATION POLICE DEPT. ": "College Station", "UNIVERSITY PARK POLICE DEPT.": "University Park",
                   "PORT ARTHUR POLICE DEPT.": "Port Arthur", "HIGHLAND PARK D.P.S.": "Highland Park", "TOWN OF CROSS ROADS POLICE DEPT.": "Cross Roads",
                   "CARRIZO SPRINGS MARSHALL'S OFFICE": "Carrizo Springs", "WEST UNIV. PLACE POLICE DEPT.": "West University Place",
                   "PORT OF GALVESTON POLICE DEPT.": None, "TEXAS A & M UNIV. POLICE DEPT.": None, "DALLAS ISD POLICE DEPT.": None,
                   "ROSE CITY MARSHAL'S OFFICE": "Rose City", "LAKEVIEW POLICE DEPT.": None,
                   "COCKRELL HILL FIRE MARSHAL'S OFFICE": None, "UNIV. OF TEXAS SYSTEM POLICE DEPT.": None}.items():
    got = b.texas_agency(name, "X")
    assert (got and got[1]) == want, (name, got)

# ---- Missouri: the text of its PDF
mo = """Table 4: Number of Stops by Race for {}
                         Total   White
 All Stops               {}      10
 Citation                {}      5
Table 5: Rates by Race
"""
agencies, stops = b.missouri_agencies(mo.format("Ladue Police Dept", 100, 40) + mo.format("Boone Co Sheriff\u2019s Dept", 50, 20)
                                      + mo.format("Missouri State Highway Patrol", 900, 300))
assert stops == 1050 and agencies == [b.Agency("place", "Ladue", None, 40), b.Agency("county", "Boone", None, 20)], (stops, agencies)
assert b.missouri_agency("University City Police Dept") == ("place", "University City")
assert b.missouri_agency("University of Missouri-Columbia Police Dept") is None

# ---- Connecticut: one row per stop
ct = [{"Department Name": n, "InterventionDispositionCode": c} for n, c in
      (("Derby", "I"), ("Derby", "M"), ("Derby", "W"), ("CSP Troop A", "I"), ("Groton City", "I"), ("Yale University", "I"))]
assert b.connecticut_agencies(ct) == [b.Agency("cousub", "Derby", None, 2), b.Agency("place", "Groton", None, 1)]

# ---- California: a workbook inside a zip, text in shared strings
with tempfile.TemporaryDirectory() as d:
    words = ["AGENCY_NAME", "REASON_FOR_STOP", "ROS_CITATION", "BUENA PARK PD", "UC-DAVIS PD"]
    rows = [(0, 1, 2)] + [(3, 1, 1)] * 2 + [(3, 2, 1), (3, 1, 0), (4, 1, 1)]
    book = io.BytesIO()
    with zipfile.ZipFile(book, "w") as z:
        z.writestr("xl/sharedStrings.xml", "<sst>" + "".join(f"<si><t>{w}</t></si>" for w in words) + "</sst>")
        z.writestr("xl/worksheets/sheet1.xml", "<sheetData>" + "".join(
            f'<row r="{i}">' + "".join(f'<c r="{c}{i}"{" t=" + chr(34) + "s" + chr(34) if c == "A" or i == 1 else ""}><v>{v}</v></c>'
                                       for c, v in zip("ABC", r)) + "</row>" for i, r in enumerate(rows, 1)) + "</sheetData>")
    path = os.path.join(d, "ca.zip")
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("Orange.xlsx", book.getvalue())
    counts = b.california_county((path, "Orange.xlsx"))
assert counts["BUENA PARK PD", "1", "1"] == 2 and sum(counts.values()) == 5, counts
assert b.california_agencies(counts) == [b.Agency("place", "Buena Park", None, 2)]
for name, want in {"VENTURA PD": ("place", "San Buenaventura (Ventura)"), "KERN CO SO": ("county", "Kern"), "KENSINGTON PD": None,
                   "KERN HIGH SCHOOL DIST PD": None, "SAN DIEGO HARBOR PD": None}.items():
    assert b.california_agency(name) == want, (name, b.california_agency(name))

# ---- Massachusetts: rows of agency, citation type and count
ma = "".join(f"<row><_x005B_A>{a}</_x005B_A><_x005B_T>{t}</_x005B_T><_x005B_N>{n}</_x005B_N></row>" for a, t, n in (
    ("Abington Police Dept. (PD_ABI)", "Civil", 522), ("Abington Police Dept. (PD_ABI)", "Criminal", 345),
    ("Abington Police Dept. (PD_ABI)", "Warning", 585), ("Boston Police Area A (PD_665)", "Civil", 2),
    ("Boston Police District E-5 (PD_BPE)", "Civil", 3), ("N. Attleboro Police Dept. (PD_NAT)", "Civil", 4), ("W. Boylston Police Dept. (PD_WBO)", "Civil", 5),
    ("MBTA Police Dept. (PD_MBT)", "Civil", 6), ("State Police Troop D-3 (PD_SD3)", "Civil", 7), ("BOSTON COLLEGE PD (PD_BOC)", "Civil", 8)))
assert b.massachusetts_agencies(ma) == [b.Agency("cousub", n, None, t) for n, t in (
    ("Abington", 867), ("Boston", 5), ("North Attleborough", 4), ("West Boylston", 5))], b.massachusetts_agencies(ma)

# ---- Maryland: a packed table, where "R" marks values repeated from the row above
answer = {"results": [{"result": {"data": {"dsr": {"DS": [{"ValueDicts": {"D0": ["Bel Air Police Department", "Hidden Police Department", "Same Police Department"]},
    "PH": [{"DM0": [{"S": [{"N": "G0", "DN": "D0"}, {"N": "M0"}], "C": [0, "183L"]}, {"C": [1, "'<5'"]}, {"C": [2, "7L"]}, {"C": [0], "R": 2}]}]}]}}}}]}
assert b.maryland_rows(answer) == [("Bel Air Police Department", 183), ("Hidden Police Department", 0), ("Same Police Department", 7),
                                   ("Bel Air Police Department", 7)], b.maryland_rows(answer)
for name, want in {"Baltimore Police Department": ("place", "Baltimore"), "Baltimore County Police Department": ("county", "Baltimore"),
                   "Prince George's County Sheriff's Office": ("county", "Prince George's"), "University Park Police Department": ("place", "University Park"),
                   "Riverdale Park Police Department": ("place", "Riverdale Park"),
                   "Pittsville Police Depatment": ("place", "Pittsville"), "Baltimore City Sheriff's Office": None, "University of Maryland Police": None,
                   "Maryland State Police": None, "Maryland Transportation Authority Police": None, "Ocean Pines Police Department": None,
                   "National Capital Park Police Montgomery County": None, "Towson University Police": None}.items():
    assert b.maryland_agency(name) == want, (name, b.maryland_agency(name))

# ---- Rhode Island: the report's table, after its line in the contents
ri = """Table B.3: Outcome of Stop (Sorted Alphabetically)
Table B.4: Number of Searches
Table B.3: Outcome of Stop (Sorted Alphabetically)
    Department Name          N        Citation       Warning
State of Rhode Island     205,974      37.0%          56.1%
Central Falls              2,028       41.7%          54.7%
RISP - Hope Valley          8,677      62.8%          34.0%
Univ Of Rhode Island        1,049      74.2%          20.6%
Foster                       902       71.3%          28.4%
Table B.4: Number of Searches (Sorted Alphabetically)
"""
assert b.rhode_island_agencies(ri) == [b.Agency("cousub", "Central Falls", None, 846), b.Agency("cousub", "Foster", None, 643)]

# ---- Illinois: the report's pages, then the table made from them
page = """Summary of Traffic Stops for 2023 - {name}                    Benchmark: Crash-based*
Panel: 1 Summary of Traffic Stops, Rates, and Rate Ratios with 95% Confidence Intervals. Total stops: {stops}. Total benchmark
Panel: 3 Summary of Outcome of Stop - Number
                            {warned}                 4 (80%)
Written Warning
                            [84% - 89%]                 [76% - 83%]
                            1,812 (14%)                 1 (20%)
Citation                                                                             0 [ NA ]
                            [13% - 15%]                 [19% - 22%]
Citation Ratio vs White
\f"""
pages = page.format(name="AURORA POLICE", stops="6,953", warned="5,136 (86%)") + \
    "Summary of Traffic Stops for 2023 - ABINGDON POLICE - INCOMPLETE STOPS DATA SUBMITTED    Benchmark\nTotal stops: 40. Total\n"
assert il.departments(pages, 2023) == {"AURORA POLICE": (6953, 1813), "ABINGDON POLICE": (40, None)}, il.departments(pages, 2023)
try:
    il.departments(page.format(name="AURORA POLICE", stops="6,954", warned="5,136 (86%)"), 2023)
    raise SystemExit("outcomes that don't add up went through")
except ValueError:
    pass
il_rows = [{"department": n, "stops": "100", "citations": c} for n, c in (
    ("ABINGDON POLICE", ""), ("COOK COUNTY SHERIFF", "50"), ("COOK COUNTY FOREST PRESERVE POLICE", "10"), ("GLENCOE DEPT. OF PUBLIC SAFETY", "20"),
    ("ILLINOIS STATE POLICE", "60"), ("MENDOTA POLICE", "100"), ("NORTH UTICA-UTICA POLICE", "20"), ("O'FALLON POLICE", "30"))]
il_want = [b.Agency("county", "COOK", None, 50), b.Agency("place", "GLENCOE", None, 20), b.Agency("place", "North Utica", None, 20),
           b.Agency("place", "O'FALLON", None, 30)]
assert b.illinois_agencies(il_rows) == il_want, b.illinois_agencies(il_rows)

# ---- outlines and rating: a county with a town in it, and a second town of the same name elsewhere
rec = {"STATEFP": "36"}
layers = {"county": [({**rec, "NAME": "Orange", "LSAD": "06"}, box(0, 40, 1)), ({**rec, "NAME": "Warren", "LSAD": "06"}, box(2, 40, 1))],
          "place": [({**rec, "NAME": "Chester", "LSAD": "47"}, box(0.4, 40.4, 0.1)), ({**rec, "NAME": "Chester", "LSAD": "57"}, box(2, 40, 0.1)),
                    ({**rec, "NAME": "La Due", "LSAD": "25"}, box(2.8, 40.1, 0.05)), ({**rec, "NAME": "Ladue", "LSAD": "25"}, box(2.7, 40.1, 0.05)),
                    ({**rec, "NAME": "Mount Kisco", "LSAD": "47"}, box(2.5, 40.5, 0.1))],
          "cousub": [({**rec, "NAME": "Chester", "LSAD": "43", "NAMELSADCO": f"{c} County"}, box(x, 40.2, 0.4)) for c, x in (("Orange", 0.2), ("Warren", 2.2))]}
out = b.Outlines("36", layers)
assert out.find(b.Agency("cousub", "Chester", "Warren", 1))[2].bounds[0] == 2.2
assert out.find(b.Agency("cousub", "Chester", None, 1)) is None  # two of them: don't guess
assert out.find(b.Agency("place", "Chester", "Orange", 1))[2].bounds[0] == 0.4
assert out.find(b.Agency("place", "Ladue", None, 1))[2].bounds[0] == 2.7  # not La Due

cities = [({"STATEFP": "25", "NAME": n, "LSAD": "25", "NAMELSADCO": "Barnstable County"}, box(1, 1, 1)) for n in ("Barnstable Town", "Lowell")]
new_england = b.Outlines("25", {"county": [], "place": [], "cousub": cities})
assert [new_england.find(b.Agency("cousub", n, None, 1))[1] for n in ("Barnstable", "Lowell")] == ["Barnstable", "Lowell"]


def road(lon, lat, daily):
    return {"aadt": str(daily), "sectionlength": "1", "line": {"type": "LineString", "coordinates": [[lon, lat], [lon, lat + 0.001]]}}


roads = b.daily_miles([road(0.45, 40.45, 10_000), road(0.1, 40.1, 1_000_000), road(2.55, 40.55, 1_000), road(2.9, 40.9, 1_000_000),
                       {"aadt": "5", "sectionlength": "1"}])
assert abs(sum(roads[2]) - 2_011_000) < 1
agencies = [b.Agency("place", "Chester", "Orange", 2_000), b.Agency("county", "Orange", None, 1_500),
            b.Agency("county", "Warren", None, 1_500), b.Agency("place", "Mount Kisco", "Warren", 400), b.Agency("place", "Nowhere", None, 3)]
areas, average, missing = b.rate(agencies, out, roads)
assert [a.name for a in missing] == ["Nowhere"]
by = {(a["kind"], a["name"]): a for a in areas}
assert abs(average - 5400 / (2_011_000 * 365) * 1e6) < 1e-6
assert by["town", "Chester"]["listed"] and not by["county", "Orange"]["listed"]
assert by["town", "Mount Kisco"]["x"] > b.FLAG_X and not by["town", "Mount Kisco"]["listed"]  # too few tickets
assert abs(by["county", "Orange"]["miles"] - 1_010_000) < 1  # the whole county's traffic

# A listed county is drawn without the town that has its own police.
by["county", "Orange"].update(listed=True, outline=by["county", "Orange"]["shape"].difference(by["town", "Chester"]["shape"]))
data = {"year": 2025, "counts": "tickets", "source": "s", "url": "u"}
doc = b.document("new-york", "New York", data, areas)
assert [a["name"] for a in doc["areas"]] == ["Chester", "Orange County"], doc["areas"]
assert [len(a["rings"]) for a in doc["areas"]] == [1, 2]
assert doc["areas"][0]["bbox"] == [40.4, 0.4, 40.5, 0.5] and doc["areas"][0]["tickets"] == 2_000

with tempfile.TemporaryDirectory() as d:
    index = {}
    b.build_state("new-york", {**data, "agencies": agencies}, [road(0.45, 40.45, 10_000), road(0.1, 40.1, 1_000_000)], layers, d, index)
    with gzip.open(os.path.join(d, "ticket-areas-new-york.json.gz")) as f:
        assert json.load(io.TextIOWrapper(f))["areas"][0]["name"] == "Chester"
    assert index["new-york"]["local_tickets"] == 5_403 and index["new-york"]["missing"] == ["place Nowhere (None): 3"]
print("ok")
