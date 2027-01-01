#!/usr/bin/env python3
"""Checks for build_deer.py on made-up roads: python3 scripts/test_build_deer.py (needs numpy and shapely)"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_deer as bd  # noqa: E402
import build_hotspots as roads  # noqa: E402


def section(route, i, daily, lat, kind=None, number=None):
    """Mile i of a road running east along [lat]."""
    x = -78 + i * 0.0182
    return roads.Section(route, float(i), 1.0, 4, float(daily), kind, number, None, 1 if kind else None, "Main St", [[(x, lat), (x + 0.0182, lat)]])


def hits(n, i, lat, year=2024, numbers=()):
    return [bd.Hit(year, 11, roads.Crash(lat, -78 + (i + 0.5) * 0.0182, False, False, False, 4, set(numbers), ""))] * n


class Deer(unittest.TestCase):
    def setUp(self):
        # A 40-mile US route, a busy street and a quiet one.
        self.sections = ([section("A", i, 5000, 37.0, "US", 17) for i in range(40)] + [section("B", i, 60000, 37.5) for i in range(20)]
                         + [section("C", i, 50, 37.8) for i in range(20)])
        self.names = lambda h: [(name, len(idx)) for name, _, idx in bd.pick("VA", h, self.sections)[0]]

    def test_lists_the_bad_miles_and_joins_neighbors(self):
        h = hits(20, 10, 37.0, numbers=[17]) + hits(20, 12, 37.0, numbers=[17]) + hits(10, 30, 37.0, numbers=[17])
        self.assertEqual(self.names(h), [("US-17", 4), ("US-17", 2)])

    def test_marks_the_worst(self):
        spread = [x for i in range(40) for x in hits(4, i, 37.0, numbers=[17])]
        found = bd.pick("VA", spread + hits(50, 5, 37.0, numbers=[17]) + hits(16, 21, 37.0, numbers=[17]), self.sections)[0]
        self.assertEqual([w for _, w, _ in found], [True, False])

    def test_busy_or_quiet_alone_is_not_enough(self):
        spread = [x for i in range(40) for x in hits(3, i, 37.0, numbers=[17])]
        busy = [x for i in range(0, 20, 2) for x in hits(9, i, 37.5)]  # many crashes, but no more than its traffic explains
        self.assertEqual(self.names(spread + busy + hits(3, 5, 37.8)), [])  # three on the quiet road are too few

    def test_reads_vdot_rows(self):
        ms = 1704067200000  # 2024-01-01 UTC
        rows = [{"CRASH_DT": ms, "LAT": 38.03, "LON": -77.34, "RTE_NM": "R-VA   US00301NB", "FUN": "MIA"},
                {"CRASH_DT": ms, "LAT": None, "LON": None, "RTE_NM": "U-VA021SC99999UK", "FUN": None},
                {"CRASH_DT": ms, "LAT": 38.0, "LON": -77.3, "RTE_NM": "R-VA021SC00641EB", "FUN": "LOC"}]
        got = bd.vdot_hits(rows)
        self.assertEqual([(h.year, h.crash.cls, h.crash.numbers) for h in got], [(2024, 4, {301}), (2024, 7, set())])

    def test_a_crash_without_a_class_needs_the_road_close_by(self):
        m = 1 / 110540
        at = lambda off, cls, numbers=(): bd.hit(2024, 11, 37.0 + off * m, -77.99, cls, numbers).crash
        got = roads.assign([at(40, 0), at(55, 0), at(55, 4), at(55, None), at(150, 0, [17]), at(10, 7)], self.sections)
        self.assertEqual([i is not None for i in got], [True, False, True, False, True, False])

    def test_reads_the_study(self):
        row = {"date_time": "2014-06-25 05:40:00", "lat_CountyCentroid": "27.08", "long_CountyCentroid": "-80.4"}
        hits, dates = bd.study_hits([{**row, "Latitude": "26.68", "Longitude": "80.34"}, {**row, "Latitude": "NA", "Longitude": "NA"},
                                     {**row, "Latitude": "89.99", "Longitude": "80.34"}, {**row, "date_time": "NA", "Latitude": "1", "Longitude": "1"}])
        self.assertEqual([(h.year, h.month, h.crash.lat, h.crash.lon) for h in hits], [(2014, 6, 26.68, -80.34)])
        self.assertEqual(dates, [(2014, 6)] * 3)

    def test_reads_mndot_route_numbers(self):
        row = {"date_time_of_incident": 1529531400000, "latitude": 44.9, "longitude": -93.4}
        got = bd.mndot_hits([{**row, "Roadway_Name": n} for n in ("USTH 12", "MNTH 371  NW", "ISTH 35E SB/ N OF MARYLAND AVE", "I-35", "CSAH 42", "160TH ST W", None)])
        self.assertEqual([h.crash.numbers for h in got], [{12}, {371}, {35}, {35}, set(), set(), set()])

    def test_reads_penndot_tables(self):
        crash = {"CRASH_YEAR": "2024", "CRASH_MONTH": "11", "DEC_LATITUDE": "40.17", "DEC_LONGITUDE": "-75.89"}
        got = bd.penndot_hits([{**crash, "CRN": "1"}, {**crash, "CRN": "2"}, {**crash, "CRN": "3", "DEC_LATITUDE": ""}],
                              [{"CRN": "1", "DEER_RELATED": "1"}, {"CRN": "2", "DEER_RELATED": "0"}, {"CRN": "3", "DEER_RELATED": "1"}],
                              [{"CRN": "1", "ROUTE": "0176"}, {"CRN": "1", "ROUTE": "2013"}, {"CRN": "2", "ROUTE": "0001"}])
        self.assertEqual([(h.year, h.month, h.crash.numbers) for h in got], [(2024, 11, {176})])

    def test_washington_miles_go_to_their_road(self):
        def mile(**a):
            x, y = -77.99, 37.0
            return {"attributes": {"RouteID": "017", **dict.fromkeys(bd.WSDOT_COUNTS, 0), **a},
                    "geometry": {"rings": [[[x - .008, y - .001], [x + .008, y - .001], [x + .008, y + .001], [x - .008, y + .001], [x - .008, y - .001]]]}}
        got = bd.wsdot_hits([mile(DeerCount=2, ElkCrashCount=1), mile(), mile(RouteID="020", DeerCount=5)], self.sections)
        self.assertEqual(len(got), 3)
        self.assertEqual(roads.assign([h.crash for h in got], self.sections), [0, 0, 0])

    def test_seasons(self):
        def year(y, counts):
            return [(y, m + 1) for m, n in enumerate(counts) for _ in range(n)]
        virginia = [41, 29, 29, 28, 38, 51, 31, 23, 31, 101, 137, 59]
        half = [41, 29, 29, 28, 38, 51, 0, 0, 0, 0, 0, 0]  # the newest year isn't all there
        self.assertEqual(bd.seasons(year(2024, virginia) + year(2025, half))[0], "NQQQNNQQQPPP")
        alaska = [187, 114, 56, 34, 44, 57, 89, 102, 119, 104, 119, 175]  # October is between two peak months
        self.assertEqual(bd.seasons(year(2024, alaska))[0], "PNQQQQNNPPPP")

    def test_keeps_the_newest_years(self):
        s = bd.source([bd.hit(y, 1, 37, -78) for y in range(1994, 2021)], self.sections)
        self.assertEqual((s.years, len(s.hits), len(s.dates)), ((2011, 2020), 10, 10))

    def test_tidies_names(self):
        self.assertEqual([bd.tidy(n) for n in ("Sunnydale Road, N", "Hollywood Road (wasilla)", "US-17", "")], ["Sunnydale Road", "Hollywood Road", "US-17", ""])

    def test_file(self):
        found, _ = bd.pick("VA", hits(30, 10, 37.0, numbers=[17]), self.sections)
        lines = bd.text(found, self.sections, "2026-12-31", (2017, 2026), "NQQQNNQQQPPP", "deer").split("\n")
        self.assertEqual((lines[0], lines[-2:], len(lines)), ("deer 2 2026-12-31 2017-2026 1 NQQQNNQQQPPP deer", ["end", ""], 4))
        name, worst, line = lines[1].split("\t")
        self.assertEqual((name, worst, ";" in line, len(line) > 5), ("US-17", "worst", False, True))


if __name__ == "__main__":
    unittest.main()
