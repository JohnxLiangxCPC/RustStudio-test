import unittest

from lite_missing_runs import positions, summarize


class MissingRuns(unittest.TestCase):
    def test_complete_bounded_input(self):
        line = "Private missing microphone: 960 frames, 2 runs 0+1 480+480"
        self.assertEqual(positions(line, "microphone", 960), [(0, 1), (480, 960)])
        self.assertIsNone(positions(line, "system", 960))
        self.assertEqual(positions("Private missing system: 960 frames, 0 runs", "system", 960), [])
        for bad in ["Private missing microphone: incomplete", line+"\n"+line, line.replace("2 runs", "1 runs"),
                    line.replace("960", "959"), line+" 400+1", line.replace("0+1", "0+0"),
                    line.replace("0+1", "0+480"), line.replace("0+1", "1+480"), line.replace("480+480", "480+481")]:
            with self.assertRaises(ValueError):
                positions(bad, "microphone", 960)

    def test_shared_bin_and_crossing_run(self):
        runs = [(0, 80), (120, 360), (384, 1440)]
        result = summarize(runs, "GGGS", [1, 3, 3, 0], [3, 3, 3, 1], [2, 1, 3, 1])
        self.assertEqual(result["multiple"], 1)
        self.assertEqual(result["frames"], 1376)
        self.assertEqual(result["longest"], 1056)
        self.assertEqual(result["bins"], dict(at_least_three_quarters_center=[1, 416, 1, 2, 1, 0],
                                              full=[2, 960, 4, 4, 3, 3], intact=[1, 0, 0, 1, 1, 0]))

    def test_same_length_different_offset_and_activity_mismatch(self):
        runs = [(0, 256), (592, 848)]
        pair = [0, 3]
        groups = summarize(runs, "GG", pair, pair, pair)["bins"]
        self.assertEqual(groups["under_three_quarters"], [1, 256, 0, 0, 0, 0])
        self.assertEqual(groups["under_three_quarters_center"], [1, 256, 2, 2, 2, 2])
        for flags in ("GS", "SG", "G"):
            with self.assertRaises(ValueError):
                summarize(runs if len(flags) == 2 else runs[:1], flags, pair, pair, pair)
