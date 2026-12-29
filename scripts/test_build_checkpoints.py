"""python3 scripts/test_build_checkpoints.py"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_checkpoints as bc  # noqa: E402


def row(**k):
    r = {"id": "t", "state": "texas", "road": "I-35", "refs": "I 35", "deg": 0, "lat": 28.0, "lon": -99.0, "place": "x"}
    return {**r, **k}


def road(coords, **props):
    return {"type": "Feature", "geometry": {"type": "LineString", "coordinates": coords}, "properties": props}


# About 100 m east and 30 m west of the listed spot.
NORTHBOUND = road([[-98.999, 27.99], [-98.999, 28.01]], ref="I 35;US 83", oneway="yes")
SOUTHBOUND = road([[-99.0003, 28.01], [-99.0003, 27.99]], ref="I 35", oneway="yes")


class Checkpoints(unittest.TestCase):
    def test_takes_the_side_going_its_way(self):
        best, bad = bc.snap([row()], [SOUTHBOUND, NORTHBOUND])
        self.assertEqual(bad, [])
        self.assertAlmostEqual(best["t"][2], -98.999, 5)
        self.assertAlmostEqual(best["t"][3], 0, 3)

    def test_two_way_road_gets_the_listed_direction(self):
        two = road([[-99.0, 28.01], [-99.0, 27.99]], ref="I 35")
        best, _ = bc.snap([row()], [two])
        self.assertAlmostEqual(best["t"][3], 0, 3)

    def test_wrong_road_or_way_or_too_far(self):
        self.assertEqual(bc.snap([row()], [SOUTHBOUND])[1], ["t"])
        self.assertEqual(bc.snap([row(refs="I 3")], [NORTHBOUND])[1], ["t"])
        self.assertEqual(bc.snap([row(lon=-99.01)], [NORTHBOUND])[1], ["t"])

    def test_road_known_by_name(self):
        r = road([[-99.0, 27.99], [-99.0, 28.01]], name="West Arivaca Road")
        self.assertEqual(bc.snap([row(refs="Arivaca Road")], [r])[1], [])

    def test_names_unlisted_ones(self):
        def node(lat, **p):
            return {"geometry": {"type": "Point", "coordinates": [-99.0, lat]}, "properties": p}
        eff = {"unsigned_ref:US:eff": "CHK099"}
        found = bc.unlisted([row(status="closed")], [node(28.001, **eff), node(29.0, **eff), node(30.0, police="checkpoint"),
                                                     node(31.0, police="checkpoint", operator="US Border Patrol"),
                                                     node(32.0, **{"unsigned_ref:US:eff": "LPOE01"})])
        self.assertEqual([f.split(",")[0] for f in found], ["29.00000", "31.00000"])

    def test_the_real_list(self):
        rows = bc.read_csv()
        self.assertGreater(len(rows), 40)
        for r in rows:
            self.assertTrue(r["road"] and r["place"], r["id"])
            self.assertTrue(25.8 < r["lat"] < 34 and -118 < r["lon"] < -97, r["id"])


if __name__ == "__main__":
    unittest.main()
