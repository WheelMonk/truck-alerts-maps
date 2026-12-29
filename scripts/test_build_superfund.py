#!/usr/bin/env python3
"""Checks for build_superfund.py on made-up sites: python3 scripts/test_build_superfund.py (needs shapely)"""
import os
import sys
import unittest

from shapely.geometry import box

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_superfund as bs  # noqa: E402

STATES = {"virginia": ("Virginia", "VA", box(-80, 36.55, -75, 39)), "north-carolina": ("North Carolina", "NC", box(-80, 34, -75, 36.55))}


def listed(id="VA1", name="Old Smelter (USARMY)", state="Virginia", status="NPL Site", lat=37.0, lon=-77.0):
    return {"properties": {"Site_EPA_ID": id, "Site_Name": name, "State": state, "City": "Town", "Status": status, "Latitude": lat, "Longitude": lon}}


def drawn(x0, y0, x1, y1, id="VA1", hole=None):
    ring = lambda a, b, c, d: [[a, b], [c, b], [c, d], [a, d], [a, b]]  # noqa: E731
    return {"properties": {"EPA_ID": id}, "geometry": {"type": "Polygon", "coordinates": [ring(x0, y0, x1, y1)] + ([ring(*hole)] if hole else [])}}


class Superfund(unittest.TestCase):
    def one(self, *a, **k):
        sites, undrawn = bs.build(*a, STATES, **k)
        self.assertEqual(len(sites), 1)
        return sites[0], undrawn

    def test_radius_by_size_and_kind(self):
        self.assertEqual([bs.radius("Old Smelter", a) for a in (0, 0.99, 1, 10, 10.1)], [1, 1, 0.5, 0.5, 0.25])
        for name in ("Kentucky Avenue Well Field", "Midessa Ground Water Plume", "San Gabriel Valley (Area 1)", "Wells G&H"):
            self.assertEqual(bs.radius(name, 0.1), 0.25, name)
        self.assertEqual(bs.radius("Sangamo Weston, Inc./Lake Hartwell", 0.1), 1)

    def test_keeps_only_listed_sites_in_our_states(self):
        others = [listed("VA2", status="Deleted NPL Site"), listed("VA3", status="Proposed NPL Site"), listed("PR1", state="Puerto Rico")]
        s, _ = self.one([listed(), *others], [drawn(-77.01, 37, -77, 37.01)])
        self.assertEqual((s["id"], s["name"], s["city"], s["states"]), ("VA1", "Old Smelter", "Town, VA", {"virginia"}))
        self.assertAlmostEqual(s["sqmi"], 0.69 * 0.553, 1)

    def test_a_site_near_the_state_line_is_in_both_files(self):
        s, _ = self.one([listed(lat=36.56)], [drawn(-77.01, 36.56, -77, 36.565)])
        self.assertEqual(s["states"], {"virginia", "north-carolina"})

    def test_joins_overlapping_shapes_and_drops_small_holes(self):
        shapes = [drawn(-77.02, 37, -77, 37.02, hole=(-77.012, 37.01, -77.01, 37.012)), drawn(-77.01, 37, -76.99, 37.02)]
        s, _ = self.one([listed()], shapes)
        text = bs.text([s], "2026-12-29")
        self.assertEqual(text.count(";"), 0)
        self.assertTrue(text.startswith("superfund 1 2026-12-29 1\nVA1\t0.5\t"))
        self.assertTrue(text.endswith("\nend\n"))

    def test_uses_the_map_point_without_an_outline(self):
        s, undrawn = self.one([listed()], [])
        self.assertEqual(undrawn, ["Old Smelter (VA)"])
        self.assertAlmostEqual(s["outline"].centroid.y, 37.0, 4)
        self.assertEqual(s["radius"], 1)


if __name__ == "__main__":
    unittest.main()
