"""Keep full media positions distinct from the worker scheduling interval."""
from unittest import TestCase

from capture_slice_xruns import post_start
from numbered_startup import END, RATE, counters, mix_ranges, startup_controls
from test_capture_slice_xruns import cycle_take


def trials():
    rows = [cycle_take() for _ in range(4)]
    for i in (1, 2):
        rows[i]["capture_slice"] = dict(mode="native", leader_ns=2100000, active_ns=500000)
    return rows


class StartupReport(TestCase):
    def test_two_orders_only_with_equal_baselines(self):
        rows = trials()
        for batch in (rows, rows[2:]+rows[:2]):
            self.assertEqual(len(startup_controls(batch)), 4)
            with self.assertRaises(ValueError):
                post_start(batch)
        for bad in (rows[:3], rows[1:]+rows[:1]):
            with self.assertRaises(ValueError):
                startup_controls(bad)
        rows[1]["capture_slice"]["leader_ns"] += 1
        with self.assertRaises(ValueError):
            startup_controls(rows)
        rows[1]["capture_slice"] = dict(mode="short", active_ns=500000, baseline_ns=2100000)
        with self.assertRaises(ValueError):
            startup_controls(rows)

    def test_failed_driver_clock_preserves_individual_rows(self):
        rows = trials()
        broken = rows[2]
        del broken["worker"], broken["cycles"]
        broken.update(stage="profile", discontinuity=dict(schedule=broken["capture_schedule"], clock_step_ns=0))
        self.assertEqual([r["continuous_clock"] for r in startup_controls(rows)], [True, True, False, True])

    def test_worker_lifetime_brackets_scheduler_interval(self):
        row = cycle_take()
        life = row["capture_lifetime"] = dict(elapsed_ns=60_000_000_000, runtime_ns=600_000_000,
                                               runnable_wait_ns=123_456_789, timeslices=350)
        self.assertEqual(counters(row), dict(lifetime_wait_ms_s=[2.057, 2.058], interval_wait_ms_s=[.999, 1.0]))
        for key in life:
            with self.assertRaises(ValueError):
                counters(dict(row, capture_lifetime=dict(life, **{key: 1})))
        row["capture_schedule"]["wait_ns"] = life["runnable_wait_ns"] = 0
        self.assertEqual(counters(row), dict(lifetime_wait_ms_s=None, interval_wait_ms_s=None))

    def test_split_mixed_loss_while_counting_each_silent_position_once(self):
        tracks = dict(system=dict(losses=[dict(start=RATE-50, frames=128)]),
                      microphone=dict(losses=[dict(start=RATE-20, frames=128)]))
        capture = dict(system=128, microphone=128, both=98)
        runs = [dict(position=start, packets=1, read=dict(both=n))
                for start, n in [(RATE-160, 127), (RATE+400, 128), (RATE+320, 128), (0, 128)]]
        out = mix_ranges(tracks, capture, runs)
        self.assertEqual(out["first_second"], dict(system_only=30, microphone_only=0, shared=20,
                                                   received_system_silence=128))
        self.assertEqual(out["remaining"], dict(system_only=0, microphone_only=30, shared=78,
                                                received_system_silence=208))
        for key in capture:
            with self.assertRaises(ValueError):
                mix_ranges(tracks, dict(capture, **{key: 1}), runs)
        for start in (-1, RATE, END-127):
            with self.assertRaises(ValueError):
                mix_ranges(tracks, capture, [dict(position=start, packets=1, read=dict(both=128))])

    def test_silence_crosses_the_boundary_independently_of_mic_loss(self):
        tracks = dict(system=dict(losses=[]), microphone=dict(losses=[dict(start=RATE, frames=128)]))
        result = mix_ranges(tracks, dict(system=0, microphone=128, both=0),
                            [dict(position=RATE-17, packets=1, read=dict(both=128))])
        self.assertEqual(result["first_second"]["received_system_silence"], 17)
        self.assertEqual(result["remaining"]["received_system_silence"], 111)
        self.assertEqual(result["remaining"]["microphone_only"], 128)
        tracks["microphone"]["losses"][0].update(start=END-128, frames=129)
        with self.assertRaises(ValueError):
            mix_ranges(tracks, dict(system=0, microphone=128, both=0), [])
