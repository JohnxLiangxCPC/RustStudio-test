"""A discontinuity remains a failure even when its outer edges match a raw gap."""
import unittest

from repeat_clocks import STEP_LIMIT, WINDOW_LIMIT
from test_worker_trace_pair import cycle
from worker_trace_pair import ProfileBreak, counters, unaligned_xruns


class RepeatClocks(unittest.TestCase):
    def check(self, stamps, pairs=((480, 1920),), *, positions=None, lower=0, driver=1440):
        records = []
        for i, ms in enumerate(stamps):
            block = cycle(i, (int(i >= 3), 4))
            block[1].update(nsec=round(ms*10**6), position=positions[i] if positions else round(ms*48),
                            cycle=i, duration=480)
            records.extend(block)
        end = (stamps[-1]+1)*10**6
        with self.assertRaises(ProfileBreak):
            counters(records, lower, end)
        clocks = dict(system=pairs, microphone=[])
        gaps = [dict(prior_frames=480, frames=b-a-480, driver_step=driver) for a, b in pairs]
        packets = dict(system=dict(gaps=gaps), microphone=dict(gaps=[]))
        return unaligned_xruns(records, lower, end, gap_pairs=clocks, packets=packets)

    def test_outer_controls_skip_repeated_and_rounded_ticks_on_both_sides(self):
        from worker_trace_pair import NODES, _counter_rows
        from repeat_clocks import gap_brackets
        records = []
        for i, ns in enumerate([1, 5, 5.000001, 10, 10, 20, 30, 30, 35, 35, 40]):
            block = cycle(i, (i, int(i >= 7)))
            block[1]["nsec"] = round(ns*10**6)
            records.extend(block)
        pairs = dict(system=[(480, 1440), (48, 480), (1440, 1920), (481, 1440)],
                     microphone=[(480, 1440)])
        data = unaligned_xruns(records, 0, 41000000, gap_pairs=pairs)
        system = data["gap_brackets"]["system"]
        self.assertEqual(system[0], dict(before_ticks=432, after_ticks=480, before=3, start_spread=1,
                                         inside=2, stop_spread=1, after=3, total=10))
        self.assertEqual(system[1:], [None]*3)
        mic, = data["gap_brackets"]["microphone"]
        self.assertEqual((mic["inside"], mic["stop_spread"], mic["total"]), (0, 1, 1))
        rows = _counter_rows(records, 0, 41000000, allow_equal=True)
        data["gap_bounds"]["system"][0]["minimum"] += 1
        with self.assertRaisesRegex(ValueError, "endpoint bounds"):
            gap_brackets(rows, 0, 41000000, dict(system=NODES[0]), pairs, data["gap_bounds"])

    def test_brackets_do_not_reuse_ticks_touching_either_sample_edge(self):
        for start, end in ((0.000001, 50), (1, 49.999999)):
            records = []
            for i, ms in enumerate([start, 10, 30, 30, 40, end]):
                block = cycle(i, (0, 0))
                block[1]["nsec"] = round(ms*10**6)
                records.extend(block)
            report = unaligned_xruns(records, 0, 50000000,
                                      gap_pairs=dict(system=[(480, 1920)], microphone=[]))
            self.assertIsNotNone(report["gap_bounds"]["system"][0])
            self.assertEqual(report["gap_brackets"]["system"], [None])

    def test_exact_endpoints_do_not_assign_an_xrun_to_a_repeated_cycle(self):
        report = self.check([1, 10, 30, 30, 30, 40, 50])
        window, = report["repeat_details"]
        self.assertEqual(window["exact"], dict(system=0, microphone=None))
        self.assertEqual(window["partial"], dict(system=[], microphone=[]))
        self.assertEqual(window["xruns"], dict(system=1, microphone=0))
        self.assertEqual(window["xruns"], report["repeat_windows"]["xruns"])
        self.assertEqual([s["clock"] for s in window["steps"]], [960, 0, 0, 480])
        self.assertEqual([s["position"] for s in window["steps"]], [960, 0, 0, 480])
        self.assertEqual([s["cycle"] for s in window["steps"]], [1]*4)
        self.assertEqual(window["position"], 1440)

    def test_partial_or_competing_intervals_and_missing_positions(self):
        stamps = [1, 10, 30, 30, 40, 50]
        for kwargs in [dict(pairs=[(480, 1440)]), dict(pairs=[(480, 1920), (1440, 2400)]),
                       dict(lower=10**7), dict(driver=None), dict(driver=1439),
                       dict(positions=[1, 480, 1440, 1440, None, 2400])]:
            with self.subTest(kwargs=kwargs):
                w, = self.check(stamps, **kwargs)["repeat_details"]
                self.assertIsNone(w["exact"]["system"])
                self.assertIn(0, w["partial"]["system"])
        w, = self.check(stamps, pairs=[(48, 480), (1920, 2400)])["repeat_details"]
        self.assertEqual(w["partial"]["system"], [])

    def test_rounding_collision_is_not_a_unique_boundary(self):
        w, = self.check([9.999999, 10, 30, 30, 40, 50])["repeat_details"]
        self.assertFalse(w["unique"])
        self.assertIsNone(w["exact"]["system"])

    def test_adjacent_controls_require_both_tracks_and_continuous_steps(self):
        def trial(*, extra=(), changed=-1, jump=-1, duration=-1):
            records = []
            for i, ms in enumerate([10, 20, 30, 40, 60, 60, 60, 70, 80, 90, 100]):
                block = cycle(i, (0, int(0 <= changed <= i)))
                block[1].update(nsec=ms*10**6, position=ms*48+int(i == jump),
                                cycle=i, duration=480 if i != duration else 240)
                records.extend(block)
            pairs = dict(system=[(1920, 3360)], microphone=[(1920, 3360), *extra])
            tracks = {name: dict(gaps=[dict(prior_frames=480, frames=b-a-480, driver_step=b-a)
                                       for a, b in edges]) for name, edges in pairs.items()}
            report = unaligned_xruns(records, 0, 110*10**6, gap_pairs=pairs, packets=tracks)
            return report["repeat_details"][0]["adjacent"]

        windows = trial()
        self.assertEqual(windows["before"], dict(offset_ns=10**7, span_ns=30*10**6, periods=3))
        self.assertEqual(windows["after"]["offset_ns"], 70*10**6)
        for option in [dict(jump=1), dict(changed=2), dict(duration=2)]:
            self.assertEqual(trial(**option), dict(windows, before=None))
        self.assertEqual(trial(extra=[(3360, 4320)]), dict(windows, after=None))
        self.assertEqual(trial(changed=8), dict(windows, after=None))

    def test_limits_do_not_truncate_totals(self):
        stamps = [1, 10] + [30]*(STEP_LIMIT+3) + [40]
        for k in range(WINDOW_LIMIT):
            stamps.extend([50+20*k, 50+20*k, 60+20*k])
        report = self.check(stamps)
        self.assertEqual(report["repeat_windows"]["count"], WINDOW_LIMIT+1)
        self.assertEqual(report["omitted_windows"], 1)
        self.assertEqual(len(report["repeat_details"]), WINDOW_LIMIT)
        w = report["repeat_details"][0]
        self.assertEqual(len(w["steps"]), STEP_LIMIT)
        self.assertEqual(w["omitted"], 4)
