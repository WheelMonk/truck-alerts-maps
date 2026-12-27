#!/usr/bin/env python3
"""Checks build_coverage.py on small made-up states. Run: python3 scripts/test_build_coverage.py (needs h3, numpy)."""
import gzip
import os
import struct
import sys
import tempfile
import unittest

import h3

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_coverage as bc  # noqa: E402


def box(w, s, e, n):
    return [(w, s), (e, s), (e, n), (w, n)]


def value(header, rows, lat, lon):
    south, west, la, lo, nr, nc = header
    if lon >= west + nc * lo:
        lon -= 360
    r, c = int((lat - south) // la), int((lon - west) // lo)
    if not (0 <= r < nr and 0 <= c < nc):
        return None
    return [v for start, v in rows[r] if start <= c][-1]


def disk(lat, lon, k, env=1):
    return {h3.str_to_int(c): env for c in h3.grid_disk(h3.latlng_to_cell(lat, lon, 9), k)}


class CoverageTest(unittest.TestCase):
    def test_neighbour_land_is_no_data_only_where_nothing_is_reported(self):
        # The outline reaches 0.05 degrees east past the state line at -78.0.
        codes = bc.combine({"att": disk(38.05, -77.98, 3)})
        header, rows, _ = bc.build_grid([box(-78.2, 38.0, -77.95, 38.2)], codes, [box(-78.0, 37, -77, 39)])
        self.assertEqual(value(header, rows, 38.15, -78.1), 0)  # own land, no service
        self.assertEqual(value(header, rows, 38.15, -77.97), bc.OUTSIDE)  # neighbour's land
        self.assertEqual(value(header, rows, 38.05, -77.98), 2)  # reported service stays
        header, rows, _ = bc.build_grid([box(-78.2, 38.0, -77.95, 38.2)], codes)
        self.assertEqual(value(header, rows, 38.15, -77.97), 0)

    def test_state_across_the_180_line(self):
        rings = [box(178, 52, 180, 53), box(-180, 52, -176, 53)]
        codes = bc.combine({"tmobile": {**disk(52.5, 179, 5), **disk(52.5, -177, 5)}})
        header, rows, _ = bc.build_grid(rings, codes)
        self.assertAlmostEqual(header[1], -182)
        self.assertAlmostEqual(header[2], bc.LAT_STEP)  # fine squares, not stretched around the globe
        self.assertEqual(value(header, rows, 52.5, 179), 2 << 4)
        self.assertEqual(value(header, rows, 52.5, -177), 2 << 4)
        self.assertEqual(value(header, rows, 52.1, -179), 0)
        self.assertIsNone(value(header, rows, 52.5, -170))

    def test_roaming_only_where_listed(self):
        self.assertEqual(bc.carrier_of("GCI Communication Corp.", "02"), "tmobile")
        self.assertIsNone(bc.carrier_of("GCI Communication Corp.", "53"))
        self.assertEqual(bc.carrier_of("AT&T Mobility", "02"), "att")

    def test_file_ends_with_roaming_only_when_there_is_some(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "x.bin")
            head = (1.0, 2.0, 0.1, 0.1, 1, 1)
            bc.write_bin(p, head, [[(0, 0)]], ["att"], "2026-06-30")
            plain = gzip.open(p).read()
            bc.write_bin(p, head, [[(0, 0)]], ["att"], "2026-06-30", [("tmobile", "GCI")])
            self.assertEqual(gzip.open(p).read(), plain + struct.pack(">BH", 1, 7) + b"tmobile" + struct.pack(">H", 3) + b"GCI")


if __name__ == "__main__":
    unittest.main()
