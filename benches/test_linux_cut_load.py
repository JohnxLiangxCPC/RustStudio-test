from unittest.mock import patch
import unittest

from linux_cut_load import load_config, summarize
from worker_trace_pair import NODES


class CutLoad(unittest.TestCase):
    row = dict(profile="720p30", stop_cut=2)

    def test_reverse_placement_and_reject_unpaired_arguments(self):
        trials = [load_config(self.row, "observe", n, 128) for n in range(1, 7)]
        self.assertEqual([t["mode"] for t in trials],
                         ["idle", "separate", "shared", "shared", "separate", "idle"])
        for audio, index, period in (("pause", 1, 128), ("observe", None, 128), ("observe", 1, None),
                                     ("observe", True, 512), ("observe", 7, 128), ("observe", 1, 256)):
            with self.assertRaises(ValueError):
                load_config(self.row, audio, index, period)

    @patch("linux_cut_load.profiles")
    def test_keep_rises_straddling_sample_reads_unassigned(self, profiles):
        profiles.return_value = {node: [dict(stamp=t, duration=128, inputs={node: x})
                                         for t, x in [(1, 0), (3, 1), (7, 2), (13, 4), (15, 8), (25, 9)]]
                                 for node in NODES}
        points = [((0, 2, (5, 6, 7)), 2), ((9, 11, (7, 12, 8)), 12), ((18, 19, (9, 13, 12)), 25)]
        config = load_config(self.row, "observe", 2, 128)
        result = summarize(config, points, [])
        self.assertEqual(result["worker"]["first"]["wait_ns"], 6)
        self.assertEqual(result["worker"]["second"]["external_frames"], 13)
        for source in result["inputs"].values():
            self.assertEqual([source[k]["xruns"] for k in ("first", "second")], [1, 4])
            self.assertEqual(source["unassigned_xruns"], 4)
        with self.assertRaisesRegex(ValueError, "progress"):
            summarize(config, [(s, 0) for s, _ in points], [])
        with self.assertRaisesRegex(ValueError, "period"):
            summarize(dict(config, period=512), points, [])
