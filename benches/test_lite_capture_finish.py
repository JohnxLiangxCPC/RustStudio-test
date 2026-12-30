import unittest

from lite_capture_finish import details, paired_edges, summarize, tick_bounds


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
