"""Compare matched workloads without projecting xruns onto ordinary recordings."""
import unittest

from capture_cost_report import compare
from test_capture_slice_report import take
from test_driver_service_report import measured


def readings():
    return dict(inner_ns=57_000_000_000, outer_ns=57_000_001_000,
                cpu_ns=500_000_000, wait_ns=12_000_000, slices=25_000)


def recording(delay):
    row = take(False)
    row.update(process_cost=dict(ticks_per_second=100, inner_ns=56_999_000_000, outer_ns=57_001_000_000,
                                 recorder=dict(user_ticks=8000, system_ticks=100),
                                 audio_server=dict(user_ticks=34, system_ticks=5)))
    if not delay:
        for key in ("worker", "paired_workers", "cycles", "aac_cuts", "one_packet", "aac_losses"):
            del row[key]
        row.update(profiler=False, gap_trace=False, capture_schedule=readings())
    else:
        row.update(gap_trace=True, driver_deadlines=dict(absent=[], repeats=[], repeat_groups=0, timer_only=0,
                                                         duplicate_rows=0, profiler_only=0))
        row["worker"].update(slices=25000)
        row["paired_workers"].update(samples=50000, timer_charges=[],
                                     sampler=dict(delay_us=delay, cpu_ns=123_000_000),
                                     total=dict(intervals=49999, span_ns=[58_000_000_000, 58_000_010_000]))
    return row


class CostReport(unittest.TestCase):
    def setUp(self):
        self.takes = [recording(delay) for delay in (None, 1000, 100, 100, 1000, None)]

    def test_scope(self):
        a, b, c, *_ = compare(self.takes)
        self.assertEqual(a["process_cpu_s"], dict(recorder=81, audio_server=.39))
        self.assertEqual(a["worker_cpu_s"], .5)
        self.assertIsNone(a["continuous_clock"])
        self.assertNotIn("sampler_cpu_s", a)
        self.assertNotIn("worker_xruns", a)
        self.assertNotIn("shared_waits", a)
        self.assertNotIn("unmatched_shared", a)
        self.assertEqual(c["shared_waits"], [])
        self.assertEqual(c["mean_step_us"], 1160.023)
        self.assertEqual(b["sampler_cpu_s"], .123)
        self.assertEqual(c["worker_xruns"], [0, 0])

    def test_shared_gap_charge_and_xruns_counted_once(self):
        from test_full_hd_wake import example

        sample = example()
        t = self.takes[2]
        t["capture"].update(system=128, microphone=128, both=128, missing=128)
        t["paired_workers"].update(sample["paired_workers"])
        t["worker"]["xruns"] = [1, 1]
        for name, track in t["cycles"].items():
            track.update(sample["cycles"][name], worker_xruns=1)
            track["gaps"][0].update(xrun_delta=1)
            p = t["paired_workers"]["packets"][name][0]
            p.update(samples_ns=[[-5_200_000, -5_190_000], [200, 220]],
                     read=dict(pair="short_short", server=[0, 33], capture=[0, 1250]))
        c = compare(self.takes)[2]
        self.assertEqual(c["shared_waits"], [dict(wait="below", xrun="both", frames=128)])
        self.assertEqual(c["unmatched_shared"], 0)
        p["read"]["server"] = [3000000, 4000000]
        with self.assertRaises(ValueError):
            compare(self.takes)

    def test_rejected_clock_keeps_both_counter_windows(self):
        row = self.takes[2]
        proof = measured()
        row["paired_workers"].update(proof.pop("paired_workers"))
        row.update(proof)
        row["capture"] = dict(self.takes[1]["capture"], missing=384, system=384, microphone=384, both=384)
        del row["cycles"], row["worker"]
        row["discontinuity"]["schedule"] = readings()
        c = compare(self.takes)[2]
        self.assertFalse(c["continuous_clock"])
        self.assertNotIn("worker_xruns", c)
        self.assertNotIn("shared_waits", c)
        self.assertEqual(c["unmatched_shared"], 384)
        self.assertEqual((c["repeats"], c["worker_wait_s"], c["media"]["shared"]), (1, .012, 384))

    def test_only_balanced_uninterrupted_trials(self):
        for rows in (self.takes[:-1], self.takes[1:]+self.takes[:1], self.takes[:1]*6):
            with self.assertRaises(ValueError):
                compare(rows)
        for key, val in (("audio_server_pause", {}), ("gap_trace", True), ("stage", "profile")):
            with self.assertRaises(ValueError):
                compare([dict(self.takes[0], **{key: val}), *self.takes[1:]])

    def test_reject_changed_settings_or_corrupt_counts(self):
        for update in (dict(ticks_per_second=250), dict(outer_ns=59_000_000_000),
                       dict(recorder=dict(user_ticks=True, system_ticks=0)),
                       dict(audio_server=dict(user_ticks=12, system_ticks=-2))):
            with self.assertRaises(ValueError):
                compare([dict(self.takes[0], process_cost=dict(self.takes[0]["process_cost"], **update)),
                         *self.takes[1:]])
        for patch in (dict(samples=49), dict(sampler=dict(cpu_ns=0, delay_us=100))):
            row = self.takes[1]
            with self.assertRaises(ValueError):
                compare([self.takes[0], dict(row, paired_workers=dict(row["paired_workers"], **patch)),
                         *self.takes[2:]])
