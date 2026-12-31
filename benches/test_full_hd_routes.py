import unittest

from full_hd_routes import intervals, plans
from lite_gap_callbacks import gap_callbacks


class FullHdRoutes(unittest.TestCase):
    def test_each_input_and_control_have_both_load_levels(self):
        cases = list(plans())
        self.assertEqual(len(cases), 6)
        for load in (None, 0):
            self.assertEqual({p["full_hd_cut"] for p in cases if p["external_nice"] == load},
                             {None, "system", "microphone"})
        self.assertTrue(all(p["draft_height"] == 1080 and p["fps"] == 30 for p in cases))

    def test_only_adjacent_losses_join(self):
        def ranges(*spans):
            return intervals(dict(spans=[dict(start=a, frames=n) for a, n in spans]), 96000)
        self.assertEqual(ranges(), [])
        self.assertEqual(ranges((0, 4), (4, 2), (7, 2)), [[0, 6], [7, 9]])
        for invalid in [((1, 2), (2, 2)), ((5, 0),), ((-1, 2),), ((95999, 2),)]:
            with self.assertRaises(ValueError):
                ranges(*invalid)

    def test_complete_and_interrupted_evidence_cannot_mix(self):
        line = "system gap trace: 0 intervals, 0 omitted"
        self.assertEqual(gap_callbacks(line, [], "system", [], interrupted=False)["gaps"], [])
        with self.assertRaises(ValueError):
            gap_callbacks("Interrupted deliveries: 60\n"+line, [], "system", [], interrupted=False)
        with self.assertRaises(ValueError):
            gap_callbacks(line, [], "system", [])
