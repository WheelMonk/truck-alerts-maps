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
    return [bd.Hit(year, roads.Crash(lat, -78 + (i + 0.5) * 0.0182, False, False, False, 4, set(numbers), ""))] * n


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

    def test_file(self):
        found, _ = bd.pick("VA", hits(30, 10, 37.0, numbers=[17]), self.sections)
        lines = bd.text(found, self.sections, "2026-12-31", (2017, 2026)).split("\n")
        self.assertEqual((lines[0], lines[-2:], len(lines)), ("deer 1 2026-12-31 2017-2026 1", ["end", ""], 4))
        name, worst, line = lines[1].split("\t")
        self.assertEqual((name, worst, ";" in line, len(line) > 5), ("US-17", "worst", False, True))


if __name__ == "__main__":
    unittest.main()
