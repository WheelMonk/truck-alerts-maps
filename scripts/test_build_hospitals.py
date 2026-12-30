#!/usr/bin/env python3
"""Checks for build_hospitals.py on made-up hospitals: python3 scripts/test_build_hospitals.py"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_hospitals as bh  # noqa: E402


def row(name, er, state="VA", city="TOWN", kind="Acute Care Hospitals"):
    return {"facility_name": name, "address": "1 MAIN ST", "citytown": city, "state": state, "zip_code": "22801", "hospital_type": kind, "emergency_services": er}


class Hospitals(unittest.TestCase):
    def test_file(self):
        rows = [row("B  HOSPITAL", "No"), row("A HOSPITAL", "Yes"), row("NOT STATED", "")]
        self.assertEqual(bh.text(rows, {1: (38.1, -78.123456)}, "2026-12-30").splitlines(), [
            "hospitals 1 2026-12-30 2", "no\tB HOSPITAL\tTOWN\tVA\t\t", "yes\tA HOSPITAL\tTOWN\tVA\t38.10000\t-78.12346", "end"])

    def test_psychiatric_is_not_an_emergency_room(self):
        self.assertTrue(bh.text([row("A", "Yes", kind="Psychiatric")], {}, "d").splitlines()[1].startswith("no\t"))

    def test_addresses(self):
        self.assertEqual(bh.batch_csv([(3, row("A", "Yes", city="A, B"))]), '3,1 MAIN ST,"A, B",VA,22801\n')

    def test_positions(self):
        answer = ('"0","1 MAIN ST, TOWN, VA, 22801","Match","Exact","1 MAIN ST, TOWN, VA, 22801","-78.5,38.25","123","L"\n'
                  '"1","2 MAIN ST, TOWN, VA, 22801","No_Match"\n"2","3 MAIN ST, TOWN, VA, 22801","Tie"\n')
        self.assertEqual(bh.positions(answer), {0: (38.25, -78.5)})


if __name__ == "__main__":
    unittest.main()
