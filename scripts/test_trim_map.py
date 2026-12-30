#!/usr/bin/env python3
"""Tests for trim_map.py. Run: python3 scripts/test_trim_map.py"""
import json
import os
import tempfile
import unittest

from pmtiles.reader import MmapSource, Reader
from pmtiles.tile import Compression, TileType, zxy_to_tileid
from pmtiles.writer import Writer

import trim_map

HERE = os.path.dirname(os.path.abspath(__file__))
RICHMOND = (-77.436, 37.541)
BALTIMORE = (-76.612, 39.290)
BRISTOL_TN = (-82.187, 36.590)  # across State Street from Virginia
BOX = (-83.7, 36.52, -75.22, 39.48)


def tile_at(z, lon, lat):
    import math
    n = 2 ** z
    y = (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n
    return z, int((lon + 180) / 360 * n), int(y)


class TrimTest(unittest.TestCase):
    def setUp(self):
        self.virginia = trim_map.with_margin(trim_map.read_outline(trim_map.OUTLINES, "virginia"), trim_map.MARGIN_MILES)

    def trim(self, tiles):
        """Trims a map with these (z, x, y) -> bytes to Virginia; returns a reader's get()."""
        d = tempfile.mkdtemp()
        src, dst = os.path.join(d, "a.pmtiles"), os.path.join(d, "b.pmtiles")
        with open(src, "wb") as f:
            w = Writer(f)
            for (z, x, y), data in sorted(tiles.items(), key=lambda t: zxy_to_tileid(*t[0])):
                w.write_tile(zxy_to_tileid(z, x, y), data)
            w.finalize({"tile_type": TileType.MVT, "tile_compression": Compression.GZIP,
                        "min_lon_e7": int(BOX[0] * 1e7), "min_lat_e7": int(BOX[1] * 1e7),
                        "max_lon_e7": int(BOX[2] * 1e7), "max_lat_e7": int(BOX[3] * 1e7),
                        "center_zoom": 0, "center_lon_e7": 0, "center_lat_e7": 0}, {"name": "test"})
        self.counts = trim_map.trim(src, dst, self.virginia)
        with open(dst, "rb") as f:
            r = Reader(MmapSource(f))
            self.header, self.metadata = r.header(), r.metadata()
            return {t: r.get(*t) for t in tiles}

    def test_detail_stays_in_the_state_and_just_past_the_line(self):
        tiles = {tile_at(z, *p): f"{z} {p}".encode() for z in (8, 10, 11, 15) for p in (RICHMOND, BALTIMORE, BRISTOL_TN)}
        got = self.trim(tiles)
        for p in (RICHMOND, BRISTOL_TN):
            for z in (8, 10, 11, 15):
                self.assertEqual(got[tile_at(z, *p)], tiles[tile_at(z, *p)])
        self.assertIsNotNone(got[tile_at(10, *BALTIMORE)])
        self.assertIsNone(got[tile_at(11, *BALTIMORE)])
        self.assertIsNone(got[tile_at(15, *BALTIMORE)])
        self.assertEqual(self.metadata, {"name": "test"})
        self.assertEqual((self.header["max_zoom"], self.header["min_lon_e7"]), (15, int(BOX[0] * 1e7)))

    def test_equal_tiles_in_a_run_are_kept_or_dropped_one_by_one(self):
        # A row of equal tiles, as open water is, from Richmond north into Pennsylvania.
        _, x, y0 = tile_at(12, *RICHMOND)
        y1 = tile_at(12, RICHMOND[0], 40.0)[2]
        tiles = {(12, x, y): b"water" for y in range(y1, y0 + 1)}
        got = self.trim(tiles)
        self.assertEqual(got[(12, x, y0)], b"water")
        self.assertIsNone(got[(12, x, y1)])
        self.assertEqual(sum(v is not None for v in got.values()), self.counts[1])

    def test_margin_is_about_ten_miles(self):
        import shapely
        south = 36.5505  # the line with North Carolina near Danville
        for miles, inside in ((8, True), (13, False)):
            self.assertEqual(shapely.contains_xy(self.virginia, -79.4, south - miles / 69.0), inside, miles)

    def test_every_state_has_an_outline(self):
        with open(os.path.join(HERE, "..", "states.json"), encoding="utf-8") as f:
            for s in json.load(f)["states"]:
                self.assertGreater(trim_map.read_outline(trim_map.OUTLINES, s["slug"]).area, 0, s["slug"])


if __name__ == "__main__":
    unittest.main()
