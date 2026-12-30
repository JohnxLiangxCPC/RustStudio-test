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

    def test_bounded_gap_evidence(self):
        from recording_xruns import gap_history
        from linux_cut_dispatch import delivery_details
        from test_linux_cut_dispatch import TEXT

        header = ("system gap trace: 64 intervals, 7 omitted\n"
                  "system input: 500 packets, forward gaps 71,\n"
                  "system gap positions: 64 from mix start\n")
        text = header + "system gap cycles: 128 to 384, missing 128 input frames\n" * 64
        with self.assertRaisesRegex(ValueError, "incomplete"):
            gap_history(text, "system")
        for bad in (text.replace("gaps 71", "gaps 72"), text.replace("64 intervals", "63 intervals")):
            with self.assertRaises(ValueError):
                gap_history(bad, "system", allow_prefix=True)
        pairs, omitted = gap_history(text, "system", allow_prefix=True)
        self.assertEqual((len(pairs), omitted), (64, 7))
        gap = dict(start=92552, frames=2048, wait_ns=10666666)
        item, = delivery_details(TEXT, "system", [gap], None)
        self.assertIsNone(item["unique_frames"])
        self.assertIsNone(item["ambiguous_frames"])
        self.assertEqual(item["dispatch"]["wait_ns"], 10666666)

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
