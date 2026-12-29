#!/usr/bin/env python3
"""Quick checks of build_ticket_areas.py on made-up data (no downloads). Needs numpy and shapely."""
import gzip
import io
import json
import os
import tempfile
import zipfile

import build_ticket_areas as b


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

# ---- outlines and rating: a county with a town in it, and a second town of the same name elsewhere
rec = {"STATEFP": "36"}
layers = {"county": [({**rec, "NAME": "Orange", "LSAD": "06"}, box(0, 40, 1)), ({**rec, "NAME": "Warren", "LSAD": "06"}, box(2, 40, 1))],
          "place": [({**rec, "NAME": "Chester", "LSAD": "47"}, box(0.4, 40.4, 0.1)), ({**rec, "NAME": "Chester", "LSAD": "57"}, box(2, 40, 0.1)),
                    ({**rec, "NAME": "Mount Kisco", "LSAD": "47"}, box(2.5, 40.5, 0.1))],
          "cousub": [({**rec, "NAME": "Chester", "LSAD": "43", "NAMELSADCO": f"{c} County"}, box(x, 40.2, 0.4)) for c, x in (("Orange", 0.2), ("Warren", 2.2))]}
out = b.Outlines("36", layers)
assert out.find(b.Agency("cousub", "Chester", "Warren", 1))[2].bounds[0] == 2.2
assert out.find(b.Agency("cousub", "Chester", None, 1)) is None  # two of them: don't guess
assert out.find(b.Agency("place", "Chester", "Orange", 1))[2].bounds[0] == 0.4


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
