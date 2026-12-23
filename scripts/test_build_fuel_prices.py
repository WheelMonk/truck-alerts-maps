#!/usr/bin/env python3
"""Checks for build_fuel_prices.py on made-up sheets: python3 scripts/test_build_fuel_prices.py"""
import datetime as dt
import json
import os

import build_fuel_prices as b

W1, W2 = dt.date(2026, 12, 14), dt.date(2026, 12, 21)


def sheet(keys, *rows, title="Weekly price"):
    return [["Back to Contents"], ["Sourcekey", *keys], ["Date", *[title] * len(keys)], *[list(r) for r in rows]]


def key(grade, area):
    return f"EM{'D' if grade == 'EPD2D' else 'M'}_{grade}_PTE_{area}_DPG"


areas = ["NUS", "R1X", "R1Y", "R1Z", "R20", "R30", "R40", "R50", "R5XCA", "SCA", "STX"]
gas_sheets = []
for n, g in enumerate(["EPMR", "EPMM", "EPMP"]):
    gas_sheets.append(sheet([key(g, x) for x in areas],
                            [W1] + [9.0] * len(areas), [W2] + [3 + n * 0.5 + i / 100 for i in range(len(areas))]))
# A series that ended a week earlier, a blank newest cell, and one that isn't a pump price.
gas_sheets.append(sheet([key("EPMR", "SOH"), "EMM_EPM0_PTE_NUS_DPG"], [W1, 2.5, 3.0], [W2, None, 3.1]))
gas = b.latest([[["Contents"]]] + gas_sheets)
assert ("regular", "SOH") not in gas
assert gas[("regular", "R1Z")] == (W2, 3.03)
assert len(gas) == 33

d_areas = [a for a in areas if a != "STX"]
diesel_keys = [key("EPD2D", x) for x in d_areas]
weekly = sheet(diesel_keys, [W2] + [4 + i / 100 for i in range(len(d_areas))])
# EIA's file also has monthly averages under the same ids, in a later sheet.
monthly = sheet(diesel_keys, [dt.date(2026, 11, 15)] + [9.0] * len(d_areas), title="Monthly price")
diesel = b.latest([weekly, monthly])
assert diesel[("diesel", "NUS")] == (W2, 4.0)

here = os.path.dirname(os.path.abspath(__file__))
slugs = [s["slug"] for s in json.load(open(os.path.join(here, "..", "states.json")))["states"]]
out = b.build(gas, diesel, slugs)
assert len(out["states"]) == 51
va, tx, ca, wa = (out["states"][s] for s in ("virginia", "texas", "california", "washington"))
assert va["regular"] == {"price": 3.03, "area": "Lower Atlantic"} and va["diesel"]["area"] == "Lower Atlantic"
assert tx["regular"] == {"price": 3.1, "area": "state"} and tx["diesel"]["area"] == "Gulf Coast"
assert ca["premium"]["area"] == "state" and ca["diesel"]["area"] == "state"
assert wa["regular"]["area"] == "West Coast without California"
assert out["week"] == {"gas": "2026-12-21", "diesel": "2026-12-21"}

try:
    b.latest([sheet([key("EPMR", "NUS")], [W2, 305.0])])
    raise SystemExit("a price of $305 should be refused")
except ValueError:
    pass
print("ok")
