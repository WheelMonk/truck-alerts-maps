"""python3 -m unittest scripts/test_build_cameras.py"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_cameras as bc  # noqa: E402


def feature(node_id, **tags):
    props = {"@type": "node", "@id": node_id}
    props.update({k.replace("__", ":"): v for k, v in tags.items()})
    return {"type": "Feature", "geometry": {"type": "Point", "coordinates": [-77.4, 37.5]}, "properties": props}


class Cameras(unittest.TestCase):
    def build(self, *features):
        with tempfile.TemporaryDirectory() as d:
            src, out = os.path.join(d, "in"), os.path.join(d, "out.json")
            with open(src, "w", encoding="utf-8") as f:
                f.writelines("\x1e" + json.dumps(x) + "\n" for x in features)
            bc.write(out, *bc.from_geojsonseq(src))
            with open(out, encoding="utf-8") as f:
                return json.load(f)

    def ids(self, doc, name):
        return [c["id"] for c in doc[name]]

    def test_plate_readers_and_ordinary_cameras_are_kept_apart(self):
        doc = self.build(
            feature(3, man_made="surveillance", surveillance__type="camera", surveillance="public", direction="90"),
            feature(1, man_made="surveillance", surveillance__type="ALPR", direction="45", manufacturer="Flock Safety"),
            feature(2, man_made="surveillance"),
        )
        self.assertEqual([1], self.ids(doc, "cameras"))
        self.assertEqual([2, 3], self.ids(doc, "surveillance"))
        self.assertEqual("Flock Safety", doc["cameras"][0]["brand"])
        self.assertEqual([90.0], doc["surveillance"][1]["dir"])

    def test_indoor_cameras_guards_and_sensors_are_left_out(self):
        doc = self.build(
            feature(1, man_made="surveillance", surveillance="indoor"),
            feature(2, man_made="surveillance", surveillance__type="guard"),
            feature(3, man_made="surveillance", surveillance__type="gunshot_detector"),
            feature(4, amenity="cafe"),
        )
        self.assertEqual([], doc["surveillance"])
        self.assertEqual([], doc["cameras"])

    def test_a_dome_sees_all_around(self):
        doc = self.build(feature(1, man_made="surveillance", camera__type="dome", camera__direction="90"))
        self.assertEqual([], doc["surveillance"][0]["dir"])


if __name__ == "__main__":
    unittest.main()
