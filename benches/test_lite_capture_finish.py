import unittest

from lite_capture_finish import contrasts, details, paired_edges, summarize, tick_bounds


def fixture():
    def point(i, shift):
        return dict(state="ordered", signal_ns=-1_000_000+shift, wait_ns=400_000, work_ns=100_000,
                    xruns=int(i >= 3))
    cycles = [dict(start=i*480, period=480, sequence=i, system=point(i, 0), microphone=point(i, 100))
              for i in range(6)]
    return dict(capture_cycles=cycles, breaks=0, skipped=0,
                loss_spans=dict(system=[[960, 1440]], microphone=[[960, 1440]]),
                windows=[dict(start=0, frames=2400, offset_ns=0, wait_ns=123, elapsed_ns=50_000_000,
                              edges=5, xruns=[1, 1], missing=[480]*3)],
                groups=dict(within=dict(edges=5, xruns=[1, 1]), boundary=dict(edges=0, xruns=[0, 0]),
                            excluded=dict(edges=0, xruns=[0, 0])),
                events=[dict(edge=2, kind="within", start=960, frames=480, xruns=[1, 1], missing=[480]*3)])


class CaptureFinish(unittest.TestCase):
    def test_tick_lower_bound_is_open(self):
        self.assertEqual(tick_bounds(1, 0, (0, 0)), (1, 20833))
        self.assertEqual(tick_bounds(0, 0, (0, 999_999_999)), (-20833, 20833))

    def test_both_inputs_and_clean_previous_pair(self):
        a, b, c = paired_edges(fixture())
        self.assertEqual([(r["edge"], r["kind"]) for r in (a, b, c)],
                         [(1, "intact"), (2, "joint"), (4, "intact")])
        self.assertEqual((b["joint_frames"], b["finish_ns"], b["window"]), (480, -499900, 0))

    def test_no_future_snapshot(self):
        mix = fixture()
        mix["capture_cycles"][3]["system"]["work_ns"] = 100_000_000
        self.assertEqual(list(paired_edges(mix))[1]["finish_ns"], -499900)

    def test_unknown_is_not_zero(self):
        mix = fixture()
        mix["capture_cycles"][2]["system"] = dict(state="unknown", wait_ns=None, xruns=0)
        row, = summarize(details([dict(connected_mix=mix, nice=0)]))
        self.assertEqual(row["outcomes"]["joint"], dict(pairs=1, unordered=1))
        self.assertEqual(row["samples"]["intact"]["windows"], 1)

    def test_clock_uncertainty_at_window_end(self):
        mix = fixture()
        at = mix["capture_cycles"][4]["microphone"]
        at["work_ns"] = 10_599_900 - 20833
        last = list(paired_edges(mix))[-1]
        self.assertIsNone(last["window"])
        at["work_ns"] -= 1
        self.assertEqual(list(paired_edges(mix))[-1]["window"], 0)

    def test_nonidentical_loss_separated(self):
        mix = fixture()
        mix["loss_spans"]["system"] = [[961, 1440]]
        for row in mix["events"] + mix["windows"]:
            row["missing"] = [479, 480, 479]
        item = list(paired_edges(mix))[1]
        self.assertEqual((item["kind"], item["joint_frames"]), ("other", 479))

    def test_no_double_count_across_outcomes_or_attempts(self):
        row = dict(attempts=[dict(connected_mix=fixture()) for _ in range(2)],
                   mode="shared", low_priority=0)
        result, = summarize(details([row, row]))
        self.assertEqual(result["samples"], {"mixed": dict(windows=4, wait_ns=492, elapsed_ns=200_000_000)})
        self.assertEqual(len(list(summarize(details([row, row]), by_take=True))), 4)

    def test_bad_common_clock_and_false_joint_rejected(self):
        for kind in ("clock", "joint"):
            mix = fixture()
            if kind == "clock":
                mix["windows"][0]["elapsed_ns"] += 30_000
            else:
                mix["events"][0]["missing"][2] -= 1
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                list(paired_edges(mix))


class Contrast(unittest.TestCase):
    def test_component_differences_and_equal_weight_per_window(self):
        rows = list(details([dict(connected_mix=fixture(), nice=0)]))
        rows[1]["signal_ns"] += 20
        rows[1]["finish_ns"] += 80
        second = [dict(d, row=2) for d in rows[:2]]
        second[1]["finish_ns"] -= 120
        result, = contrasts(rows + second)
        self.assertEqual((result["joint"], result["intact"], result["windows"]), (2, 3, 2))
        self.assertEqual((result["later"], result["earlier"], result["tied"]), (1, 1, 0))
        self.assertEqual((result["mean_finish_ns"], result["mean_signal_ns"], result["mean_span_ns"]),
                         (20, 20, 0))
        self.assertEqual(len(list(contrasts(rows + second, by_take=True))), 2)

    def test_last_wake_and_last_finish_can_be_different_inputs(self):
        mix = fixture()
        # The microphone wakes last, while the system endpoint finishes last.
        mix["capture_cycles"][2]["system"]["work_ns"] += 500
        mix["capture_cycles"][2]["microphone"]["wait_ns"] += 140
        rows = list(details([dict(connected_mix=mix, nice=0)]))
        self.assertEqual((rows[1]["awake_ns"], rows[1]["finish_ns"]), (-599760, -499500))
        result, = contrasts(rows)
        self.assertEqual((result["mean_until_awake_ns"], result["mean_after_awake_ns"],
                          result["mean_span_ns"]), (140, 260, 400))

    def test_distinct_clocks_do_not_pair(self):
        a, b, _ = details([dict(connected_mix=fixture(), nice=0)])
        for delta in (dict(window=None), dict(window=1), dict(row=2), dict(take=2),
                      dict(period=512), dict(nice=19), dict(mode="shared"), dict(kind="other")):
            with self.subTest(delta=delta):
                self.assertFalse(list(contrasts([a, b | delta])))

    def test_tie_and_half_ns_sign(self):
        rows = list(details([dict(connected_mix=fixture(), nice=0)]))
        self.assertEqual(next(contrasts(rows))["tied"], 1)
        rows[0]["finish_ns"] += 1
        self.assertEqual(next(contrasts(rows))["earlier"], 1)

    def test_repeated_edge_is_invalid(self):
        rows = list(details([dict(connected_mix=fixture(), nice=0)]))
        with self.assertRaises(ValueError):
            list(contrasts(rows + rows))


class WakeSeparation(unittest.TestCase):
    def one(self, mix):
        return next(contrasts(details([dict(connected_mix=mix, nice=0)])))

    def test_equal_delay_preserves_separation(self):
        mix = fixture()
        for name in ("system", "microphone"):
            mix["capture_cycles"][2][name]["wait_ns"] += 750
        result = self.one(mix)
        self.assertEqual(result["wake_direction"], {"both_later": 1})
        self.assertEqual(result["mean_until_first_wake_ns"], 750)
        self.assertEqual(result["mean_wake_gap_ns"], 0)

    def test_delay_only_on_the_later_route(self):
        mix = fixture()
        mix["capture_cycles"][2]["microphone"]["wait_ns"] += 100
        result = self.one(mix)
        self.assertEqual(result["wake_direction"], {"one_or_both_unchanged": 1})
        self.assertEqual(result["mean_until_first_wake_ns"], 0)
        self.assertEqual(result["mean_wake_gap_ns"], 100)

    def test_early_input_switch_and_opposite_shifts(self):
        mix = fixture()
        tick = mix["capture_cycles"][2]
        tick["microphone"]["wait_ns"] -= 200
        tick["system"]["wait_ns"] += 300
        result = self.one(mix)
        self.assertEqual(result["wake_direction"], {"opposite": 1})
        self.assertEqual(result["mean_until_first_wake_ns"], -100)
        self.assertEqual(result["mean_wake_gap_ns"], 300)
        self.assertEqual(result["mean_until_awake_ns"], 200)
        self.assertEqual((result["mean_microphone_wake_ns"], result["mean_system_wake_ns"]),
                         (-200, 300))

    def test_do_not_cancel_opposite_orders_in_the_same_window(self):
        mix = fixture()
        tick = mix["capture_cycles"][4]
        tick["system"]["wait_ns"] += 100
        tick["microphone"]["wait_ns"] -= 100
        result = self.one(mix)
        self.assertEqual(result["mean_wake_gap_ns"], 0)
        self.assertEqual(result["wake_direction"], {"opposite": 1})

    def test_classify_before_rounding_and_skip_unordered(self):
        mix = fixture()
        for name in ("system", "microphone"):
            mix["capture_cycles"][1][name]["wait_ns"] += 1
        result = self.one(mix)
        self.assertEqual(result["mean_system_wake_ns"], 0)
        self.assertEqual(result["wake_direction"], {"both_earlier": 1})
        mix["capture_cycles"][2]["microphone"] = dict(state="unknown", wait_ns=None, xruns=0)
        self.assertFalse(list(contrasts(details([dict(connected_mix=mix, nice=0)]))))
