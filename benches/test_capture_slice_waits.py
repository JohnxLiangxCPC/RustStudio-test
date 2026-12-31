from unittest import TestCase

from capture_slice_waits import classify, coverage, driver_comparison, matched_load
from capture_slice_xruns import PHASES
from test_capture_slice_report import take
from test_full_hd_repeat_report import rejected_take


def clean(native):
    t = take(False)
    if native:
        t["capture_slice"] = dict(mode="native", leader_ns=2100000, active_ns=500000)
    t["gap_trace"] = True
    for track in t["cycles"].values():
        track.update(xruns=0, rises=[], xrun_intervals={k: dict(xruns=0, unpaired=0) for k in PHASES})
    return t


def event(lo=2666667, hi=2666668, delta=1):
    return dict(frames=128, system=dict(capture_minus_server_ns=[2666667, None], xrun_delta=2),
                microphone=dict(capture_minus_server_ns=[lo, hi], xrun_delta=delta))


class MatchedLoad(TestCase):
    def setUp(self):
        self.rows = [clean(mode) for mode in (True, False, False, True)]

    def test_fractional_period_one_unbounded_route_and_zero_increment(self):
        self.assertEqual(classify(event()), ("both_long", "both"))
        self.assertEqual(classify(event(2666666, 2666667, 0)), ("unknown", "system"))
        self.assertEqual(classify(event(None, 2666666, None)), ("below", "unknown"))
        self.assertEqual(classify(event(None, None)), ("unknown", "both"))
        e = event()
        e["system"]["xrun_delta"] = 0
        self.assertEqual(classify(e), ("both_long", "microphone"))
        e["microphone"]["xrun_delta"] = 0
        self.assertEqual(classify(e), ("both_long", "neither"))

    def test_real_signal_spacing_is_independent_of_nominal_period_and_raw_wait(self):
        e = event(1_100_000, 1_200_000)
        e.update(start=4000, driver_spacing_ns=1_100_000)
        for name in ("system", "microphone"):
            e[name].update(capture_ns=2_700_000, both_driver_signals_inside=None, exit_to_dequeue_ns=4000)
        r = driver_comparison(e)
        self.assertEqual((r["nominal"], r["actual"], r["capture_both_long"]), ("below", "both_long", True))
        self.assertTrue(r["capture_reaches_spacing"])
        self.assertEqual(r["signals_inside"], [None, None])
        self.assertIsNone(driver_comparison(e | dict(driver_spacing_ns=None))["capture_reaches_spacing"])
        self.assertFalse(driver_comparison(e | dict(driver_spacing_ns=2_700_001))["capture_reaches_spacing"])
        e["microphone"]["capture_ns"] = 2_666_666
        for spacing, expected in ((1_100_001, "unknown"), (1_200_001, "below"), (None, "unavailable")):
            r = driver_comparison(e | dict(driver_spacing_ns=spacing))
            self.assertEqual((r["actual"], r["capture_both_long"]), (expected, False))
        for bad in (0, -1, True, 1.5):
            with self.assertRaises(ValueError):
                driver_comparison(e | dict(driver_spacing_ns=bad))

    def test_joint_coverage_counts_mix_frames_once(self):
        data = dict(events=[event(), event(delta=0), event(None, None)], shared=512, unmatched=128,
                    capture_excess_frames=256)
        self.assertEqual(coverage(data), {("both_long", "both"): 128, ("both_long", "system"): 128,
                                          ("unknown", "both"): 128})
        for key in ("shared", "capture_excess_frames", "unmatched"):
            with self.assertRaises(ValueError):
                coverage(data | {key: 0})

    def test_valid_orders_retain_clean_recordings_without_fabricated_events(self):
        for rows in (self.rows, self.rows[2:]+self.rows[:2]):
            report = matched_load(rows)
            self.assertEqual(report["rejected"], [])
            self.assertEqual(report["comparison"]["native"]["cells"], [])
            self.assertEqual(report["comparison"]["inherited"]["unmatched"], 0)
            self.assertEqual([r["take"] for r in report["takes"]], [1, 2, 3, 4])

    def test_keep_rejected_slots_without_totals_or_per_gap_assignment(self):
        t = self.rows[1]
        del t["cycles"]
        bad = rejected_take()
        bad["paired_workers"]["sampler"] = t["paired_workers"]["sampler"]
        bad["capture"] = t["capture"] | bad["capture"] | dict(system=384, microphone=256, both=256)
        t.update(bad)
        report = matched_load(self.rows)
        self.assertEqual(report["rejected"], [2])
        self.assertNotIn("comparison", report)
        r = report["takes"][1]
        self.assertEqual((r["unmatched"], r["cells"], r["repeated_edges"]), (256, [], 1))
        self.assertNotIn("worker", r)
        self.assertNotIn("intervals", r)
        t["paired_workers"]["sampler"]["delay_us"] = 800
        with self.assertRaisesRegex(ValueError, "sampling"):
            matched_load(self.rows)

    def test_allow_no_unbalanced_or_mixed_controls(self):
        for rows in (self.rows[:3], self.rows[::-1][1:]+self.rows[:1]):
            with self.assertRaises(ValueError):
                matched_load(rows)
        for change in (dict(driver_deadlines={}), dict(audio_player_pause={}), dict(pause={}),
                       dict(cgroup=dict(quota_us=20)), dict(gap_trace=False), dict(driver_timer_error="lost")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                matched_load([self.rows[0] | change, *self.rows[1:]])
        for t in self.rows:
            t["driver_deadlines"] = dict(duplicate_rows=0)
        self.rows[0]["driver_deadlines"]["duplicate_rows"] = 1
        with self.assertRaisesRegex(ValueError, "timer"):
            matched_load(self.rows)
