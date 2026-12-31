import unittest

from full_hd_wake import summarize
from test_full_hd_return_order import gap


def example():
    tracks, pairs = {}, {}
    for name in ("system", "microphone"):
        g = gap(60, 100, 70)
        g["wait_ns"] = 1250
        d = g["dispatch"]
        d.update(callback_cycle_ns=[130, 140], waited_period=False,
                 poll_ns=dict(wait=4000, after=30, first_to_input=30, input_to_dequeue=10))
        d["order"].update(prior_driver_ns=-1200, return_driver_ns=50, prior_input_ns=-1155)
        d["signals"]["preceding"] = dict(cycle=11, exit_minus_signal_ns=[1255, 1265])
        tracks[name] = dict(gaps=[g])
        pairs[name] = [dict(returning_ns=[170, 180], read=dict(capture=[0, 1250]),
                            through_driver_max_ns=1000, after_driver_min_ns=250)]
    return dict(stage="complete", capture=dict(both=128), cycles=tracks, paired_workers=dict(packets=pairs))


class WakeTiming(unittest.TestCase):
    def test_driver_and_input_clocks_are_distinct(self):
        take = example()
        d = take["cycles"]["system"]["gaps"][0]["dispatch"]
        d["order"].pop("prior_input_ns")
        row, = summarize(take)["events"]
        self.assertNotIn("input_residual_ns", row["system"])
        mic = row["microphone"]
        self.assertEqual(mic["driver_residual_ns"], [50, 60])
        self.assertEqual(mic["input_residual_ns"], [5, 15])
        self.assertEqual(mic["exit_minus_return_ns"], [50, 60])
        self.assertEqual(mic["dequeue_minus_exit_ns"], 70)
        self.assertTrue(mic["both_inside"])
        self.assertTrue(mic["compressed"])

    def test_no_guess_at_touching_or_unobserved_boundaries(self):
        take = example()
        d = take["cycles"]["system"]["gaps"][0]["dispatch"]
        d["poll_ns"]["wait"] = 1300
        self.assertIsNone(summarize(take)["events"][0]["system"]["both_inside"])
        d["poll_ns"]["wait"] = 1299
        self.assertFalse(summarize(take)["events"][0]["system"]["both_inside"])
        d["order"]["prior_driver_ns"] = -2_666_665
        self.assertEqual(summarize(take)["unmatched"], 128)
        take = example()
        take["paired_workers"]["packets"]["microphone"][0]["read"] = None
        self.assertEqual(summarize(take)["unmatched"], 128)
        take["discontinuity"] = {}
        self.assertEqual(summarize(take)["events"], [])

    def test_reject_inconsistent_records(self):
        for key, value in (("prior_driver_ns", -2000), ("prior_input_ns", -1000), ("exit_ns", [101, 111])):
            take = example()
            take["cycles"]["system"]["gaps"][0]["dispatch"]["order"][key] = value
            with self.assertRaises(ValueError):
                summarize(take)
        for key, value in (("read", dict(capture=[0, 1249])), ("returning_ns", [171, 181]),
                           ("after_driver_min_ns", 251)):
            take = example()
            take["paired_workers"]["packets"]["system"][0][key] = value
            with self.assertRaises(ValueError):
                summarize(take)

    def test_exact_half_is_not_compressed_and_negative_differences_survive(self):
        take = example()
        take["capture"]["both"] = 480
        for name in ("system", "microphone"):
            g = take["cycles"][name]["gaps"][0]
            g.update(prior_frames=480, frames=480, shared_frames=480, driver_step=960, wait_ns=5_000_100)
            g["dispatch"]["order"]["prior_driver_ns"] = -4_999_950
            p = take["paired_workers"]["packets"][name][0]
            p["read"]["capture"] = [0, None]
            p["after_driver_min_ns"] = 4_999_100
        row, = summarize(take)["events"]
        self.assertFalse(row["system"]["compressed"])
        self.assertEqual(row["system"]["driver_residual_ns"], [-50, -40])
