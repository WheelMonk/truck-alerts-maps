"""Made-up roads around one spot in Virginia, to check that every trail is drawn once."""
import gzip
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import build_trails as t  # noqa: E402

LAT, LON = 36.67, -75.92
KX = t.M_DEG * 0.8021  # cos(36.67)
ROAD = "PASSENGER VEHICLE|HIGH CLEARANCE VEHICLE|MOTOR VEHICLE >10,000 GVW|TRUCK|BUS|MOTOR HOME"


def at(x, y):
    return [LON + x / KX, LAT + y / t.M_DEG]


def way(x0, y0, x1, y1, highway="track", **tags):
    return {"type": "Feature", "properties": {"highway": highway, **tags},
            "geometry": {"type": "LineString", "coordinates": [at(x0 + (x1 - x0) * k / 5, y0 + (y1 - y0) * k / 5) for k in range(6)]}}


def agency(fid, x0, y0, x1, y1, use=ROAD, road=True, **p):
    f = way(x0, y0, x1, y1)
    f["geometry"] = {"type": "MultiLineString", "coordinates": [f["geometry"]["coordinates"]]}
    f["properties"] = {"FEATURE_ID": fid, "FEATURE_NAME": fid, "ALLOWED_USE": use, "_road": road, "_src": "test", **p}
    return f


def run(feats, ways):
    with tempfile.TemporaryDirectory() as d:
        a, o, out, rev = (os.path.join(d, n) for n in ("a.json", "o.seq", "out.gz", "rev.json"))
        with open(a, "w") as f:
            json.dump({"features": feats}, f)
        with open(o, "w") as f:
            f.writelines("\x1e" + json.dumps(w) + "\n" for w in ways)
        subprocess.run([sys.executable, os.path.join(HERE, "build_trails.py"), "match", "--agency", a, "--osm", o,
                        "--out", out, "--review", rev], check=True, stderr=subprocess.DEVNULL)
        with gzip.open(out) as f, open(rev) as r:
            return {x["id"]: x for x in json.load(f)["trails"]}, json.load(r)["features"]


def xs(trail):
    return [(p[0] - LON) * KX for ln in trail["lines"] for p in ln["pts"]]


def ys(trail):
    return [(p[1] - LAT) * t.M_DEG for ln in trail["lines"] for p in ln["pts"]]


class Matching(unittest.TestCase):
    def test_same_road_sits_on_openstreetmaps_line(self):
        got, rev = run([agency("A", 12, 0, 12, 1000)], [way(0, -100, 0, 1100, name="Refuge Road")])
        self.assertEqual([1], [ln["m"] for ln in got["A"]["lines"]])
        self.assertEqual(0, got["A"]["lines"][0]["label"])  # the base map already names it
        self.assertLess(max(abs(x) for x in xs(got["A"])), 1.5)
        self.assertFalse(rev)

    def test_new_trail_is_added_even_where_it_crosses_a_road(self):
        got, rev = run([agency("A", -500, 0, 500, 0)], [way(0, -500, 0, 500)])
        self.assertEqual([0], [ln["m"] for ln in got["A"]["lines"]])
        self.assertFalse(rev)

    def test_parallel_tracks_go_to_review(self):
        got, rev = run([agency("A", 0, 0, 0, 1000)], [way(-10, 0, -10, 1000), way(11, 0, 11, 1000)])
        self.assertFalse(got)
        self.assertEqual(1, len(rev))

    def test_name_settles_parallel_tracks(self):
        got, rev = run([agency("North Dike Rd", 0, 0, 0, 1000)], [way(-10, 0, -10, 1000), way(11, 0, 11, 1000, name="North Dike Road")])
        self.assertAlmostEqual(11, xs(got["North Dike Rd"])[0], delta=1.5)
        self.assertFalse(rev)

    def test_footpath_beside_the_road_is_not_the_road(self):
        got, _ = run([agency("A", 0, 0, 0, 1000)], [way(-9, 0, -9, 1000, "service"), way(3, 0, 3, 1000, "footway")])
        self.assertAlmostEqual(-9, xs(got["A"])[0], delta=1.5)

    def test_similar_line_farther_off_is_not_drawn_twice(self):
        got, rev = run([agency("A", 40, 0, 40, 1000)], [way(0, 0, 0, 1000)])
        self.assertFalse(got)
        self.assertEqual(1, len(rev))

    def test_road_that_runs_on_past_openstreetmap(self):
        got, _ = run([agency("A", 8, 0, 8, 1000)], [way(0, 0, 0, 500)])
        self.assertEqual([1, 0], [ln["m"] for ln in got["A"]["lines"]])
        a, b = got["A"]["lines"]
        self.assertEqual(a["pts"][-1], b["pts"][0])  # no gap

    def test_listed_twice_is_drawn_once_as_the_road(self):
        got, _ = run([agency("B", 5, 0, 5, 800, "Hiker/Pedestrian", road=False), agency("A", 0, 0, 0, 800)], [])
        self.assertEqual({"A"}, set(got))

    def test_branch_off_a_listed_road_is_kept(self):
        got, _ = run([agency("A", 0, 0, 0, 800), agency("B", 0, 400, 300, 400)], [])
        self.assertEqual({"A", "B"}, set(got))

    def test_water_trails_left_out(self):
        self.assertFalse(run([agency("A", 0, 0, 0, 800, "Canoe|Kayak", road=False)], [])[0])


class Words(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual("truck", t.kind_of(ROAD)[0])
        self.assertEqual("truck", t.kind_of("Highway Vehicle|Hiker/Pedestrian|Bicycle")[0])
        self.assertEqual("atv", t.kind_of("ATV|Hiker/Pedestrian")[0])
        self.assertEqual("foot", t.kind_of('Hiker/Pedestrian|Over-Snow Vehicle <= 50"|Non-Motor Snow Traffic')[0])
        self.assertEqual("water", t.kind_of("Motorized Watercraft|Canoe|Kayak")[0])
        self.assertEqual("foot", t.kind_of("Hiker/Pedestrian|Canoe|Kayak")[0])
        self.assertEqual("unknown", t.kind_of("Allowed use information not available at this time, please refer to the ORIGIN_AGENCY to learn more.")[0])

    def test_seasons(self):
        self.assertEqual([[501, 930]], t.season_of("Open 05/01-09/30", "foot")[1])
        self.assertEqual([[716, 430]], t.season_of("Open 07/16-04/30", "truck")[1])
        self.assertEqual([[901, 331]], t.season_of("Hiker/Pedestrian = 09/01\u201303/31", "foot")[1])
        for words in ("Open 09/02-04/14?", "Winter only.", "Closed Sept. 1 through Dec. 10",
                      "Hiker/Pedestrian=01/01-12/31|Bicycle=05/15-08/15|Pets=01/01-12/31"):
            self.assertEqual((words, None), t.season_of(words, "foot"))
        # Walking dates say nothing about trucks.
        self.assertIsNone(t.season_of("Hiker/Pedestrian = 04/01-10/31", "truck")[1])
        self.assertEqual(("", None), t.season_of("Season open information not available at this time, please refer to the ORIGIN_AGENCY to learn more.", "truck"))


if __name__ == "__main__":
    unittest.main()
