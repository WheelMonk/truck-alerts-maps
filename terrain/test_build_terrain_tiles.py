"""python3 -m unittest terrain/test_build_terrain_tiles.py"""
import io
import os
import sys
import unittest

import numpy as np
from PIL import Image

sys.path.insert(0, os.path.dirname(__file__))
import build_terrain_tiles as b


class Tiles(unittest.TestCase):
    def tearDown(self):
        b.SQUARES.clear()

    def test_heights_come_back_from_the_picture(self):
        h = np.full((b.SIZE, b.SIZE), 1234.4, np.float32)
        h[0, 0] = -3
        p = np.asarray(Image.open(io.BytesIO(b.encode(h))).convert("RGB")).astype(int)
        back = p[..., 0] * 256 + p[..., 1] + p[..., 2] / 256 - 32768
        self.assertEqual((back[5, 5], back[0, 0]), (1234, -3))

    def test_a_slope_lands_where_it_belongs(self):
        # 0 m on the south edge of the square, 1200 m on its north edge.
        b.SQUARES[(38, -79)] = np.repeat(np.linspace(1200, 0, 1201)[:, None], 1201, 1).astype(np.int16)
        zoom, x, y = 10, int((-78.5 + 180) / 360 * 1024), 394
        h = b.heights((zoom, x, y))
        lat = b.lat_at(y + 100.5 / b.SIZE, zoom)
        self.assertTrue(38 < lat < 39)
        self.assertAlmostEqual(h[100, 256], (lat - 38) * 1200, delta=1)

    def test_no_square_is_sea_level(self):
        self.assertEqual(b.heights((10, 290, 394)).max(), 0)


if __name__ == "__main__":
    unittest.main()
