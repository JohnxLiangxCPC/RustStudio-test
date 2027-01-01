"""Compare signal and scheduler evidence without selecting a repeated tick."""
from unittest import TestCase

from numbered_gaps import gap_report
from numbered_returns import gap_packets
from numbered_return_report import compare
from test_numbered_return_report import example


def trial():
    take = example()
    take["numbered_returns"].update(gap_packets=[2], runs=[[0, 2048, 1], [1, 0, 9]])
    return take


class NativeGaps(TestCase):
    def test_exact_binding_and_missing_coverage(self):
        take = trial()
        result = compare(take)["source_edges"]
        event, = result["gaps"]
        self.assertEqual(event["source_skip"], 0)
        self.assertEqual((event["shared"], event["system_only"], event["frames"]), (128, 0, 128))
        self.assertEqual(event["rejected"], [False, False])
        self.assertTrue(event["following_rejected"])
        self.assertEqual(event["xruns"], [2, 2])
        self.assertFalse(event["waited_period"])
        self.assertEqual(result["other_edges"], dict(overlap=1, rejected_edge=2, continuous=5))
        take["numbered_returns"]["gap_packets"] = [3]
        with self.assertRaises(ValueError):
            compare(take)

    def test_no_rejections_unknown_ends_and_flat_clock(self):
        take = trial()
        take["rejections"]["system"]["rows"].clear()
        take["rejections"]["system"].pop("repeated_returns")
        take["input_sizes"]["system"]["rejected_frames"] = 0
        data = take["numbered_returns"]
        data.update(events=[], verified=9, runs=[[0, 0, 1], [2, 256, 8]])
        take["packets"] = take.pop("cycles")
        take["stage"] = "profile"
        bound = dict(minimum=0, maximum=2, observations=[1, 2])
        take["discontinuity"] = dict(unaligned=dict(gap_bounds=dict(system=[bound])))
        result = compare(take)["source_edges"]
        event, = result["gaps"]
        self.assertIsNone(event["source_skip"])
        self.assertEqual(event["xruns"], [0, 2])
        self.assertEqual(result["other_edges"], dict(unknown=1, continuous=7))
        data.update(verified=10, runs=[[0, 0, 2], [2, 384, 8]])
        self.assertEqual(gap_report(take)["gaps"][0]["source_skip"], 128)
        data["runs"][1][1] = 128
        self.assertEqual(gap_report(take)["gaps"][0]["source_skip"], -128)

    def test_gap_index_requires_complete_monotone_delivery_ids(self):
        text = ("system gap trace: 2 intervals, 0 omitted\n"
                "system gap cycles: 0 to 256, missing 128 input frames\n"
                "system gap cycles: 384 to 640, missing 128 input frames\n"
                "system gap native: 0 packet 1 driver 256\n"
                "system gap native: 1 packet 3 driver 256")
        self.assertEqual(gap_packets(text, 4), [1, 3])
        for invalid in ("1 packet 1", "0 packet 3", "1 packet 4", ""):
            with self.assertRaises(ValueError):
                gap_packets(text.replace("1 packet 3", invalid), 4)
        for bad in ([False], [2, 2], [10], []):
            take = trial()
            take["numbered_returns"]["gap_packets"] = bad
            with self.assertRaises(ValueError):
                gap_report(take)
