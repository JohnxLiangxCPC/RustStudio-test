import unittest

from fixture_windows import anchor, regions
from test_full_hd_repeat_report import rejected_take


class MixClock(unittest.TestCase):
    def setUp(self):
        self.data = rejected_take()["discontinuity"]["unaligned"]
        self.data["repeat_details"][0]["offset_ns"] = 1000100
        self.text = ("system gap cycles: 48000 to 48384, missing 256 input frames\n"
                     "Mix anchor system: 20 frames from first gap cycle")
        self.stamps = [0, 1000000, 6333333, 6333333, 9000000, 11000000, 16000000]

    def read(self):
        rows = [dict(type="clock", nsec=10**9+x) for x in self.stamps]
        return anchor(self.text, rows, 10**9-100, 2*10**9, self.data)

    def test_half_open_mix_boundaries_are_relative_to_the_same_origin(self):
        mapping = self.read()
        self.assertEqual(mapping, dict(observed=[-20, 748], first_offset_ns=100, windows=[[28, 412]]))
        self.assertEqual(regions(self.data, mapping), [(0, 28, "outside"), (28, 412, 0),
                                                      (412, 748, "outside"), (748, 2880000, "unobserved")])
        self.text = ""
        self.assertIsNone(self.read())

    def test_round_each_boundary_before_subtracting(self):
        # The first and last samples are either side of half a 48 kHz tick.
        self.stamps[0] += 10416
        self.stamps[1] += 10417
        self.stamps[4] += 10417
        self.data["span_ns"] -= 10416
        self.data["repeat_details"][0]["offset_ns"] += 10417
        mapping = self.read()
        self.assertEqual(mapping["windows"], [[29, 413]])
        self.assertIn((29, 413, 0), regions(self.data, mapping))

    def test_reject_colliding_clocks_and_contradictory_anchors(self):
        self.stamps[5] = 9000001
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.read()
        self.stamps[5] = 11000000
        self.text += ("\nmicrophone gap cycles: 48000 to 48384, missing 256 input frames\n"
                      "Mix anchor microphone: 21 frames from first gap cycle")
        with self.assertRaisesRegex(ValueError, "inconsistent"):
            self.read()

    def test_reject_missing_windows_and_edited_positions(self):
        mapping = self.read()
        for change in (dict(observed=[0, 400]), dict(windows=[]), dict(windows=[[29, 413]])):
            with self.assertRaises(ValueError):
                regions(self.data, mapping | change)
        with self.assertRaises(ValueError):
            regions(self.data | dict(omitted_windows=1), mapping)
        self.data["repeat_details"][0]["unique"] = False
        with self.assertRaises(ValueError):
            self.read()
