"""Callback clock bounds and actual dequeue-to-mixer delays."""
import unittest

from fixture_delivery import attach, describe
from test_full_hd_wake import example


def sample():
    gap = example()["cycles"]["system"]["gaps"][0]
    dispatch = gap["dispatch"]
    dispatch["handoff_ns"] = dict(dequeue_step=5333300, delivery_step=5333400, previous=200,
                                  held=80, producer=120, consumer=100, total=300)
    dispatch["signals"]["returning"].update(observed=13, wake_ns=65)
    return gap


class Delivery(unittest.TestCase):
    def test_ordered_wake_with_late_snapshot_and_nonzero_handoff(self):
        row = describe(sample())
        self.assertTrue(row["short_wait"])
        self.assertEqual(row["state"], "ordered")
        self.assertEqual(row["delivery_minus_signal_ns"], [410, 420])
        self.assertEqual(row["delivery_minus_awake_ns"], [345, 355])
        self.assertEqual(row["signal_spacing_ns"], 1215)
        self.assertIs(row["both_in_final"], True)
        self.assertNotIn("both_in_earlier_ready", row)
        for duration, expected in ((1255, None), (1265, None), (1266, True), (1254, False)):
            gap = sample()
            gap["dispatch"]["poll_ns"]["wait"] = duration
            self.assertIs(describe(gap)["both_in_final"], expected)
        self.assertEqual(row["exit_minus_signal_ns"], [40, 50])
        self.assertEqual(row["exit_to_dequeue_ns"], 70)

    def test_unobserved_wakes_and_different_widths(self):
        gap = sample()
        for wake, status in [(None, "no_wake"), (0, "outside"), (48, "uncertain")]:
            gap["dispatch"]["signals"]["returning"]["wake_ns"] = wake
            row = describe(gap)
            self.assertEqual(row["state"], status)
            self.assertNotIn("delivery_minus_awake_ns", row)
        for changes, state in [(dict(wait_ns=None), "no_wait_sample"), (dict(aligned=False), "unmatched"),
                               (dict(returning=11), "unmatched"), (dict(frames=256), "unmatched")]:
            row = describe(dict(gap, **changes))
            self.assertEqual(row["state"], state)
            self.assertEqual(row["handoff_ns"], 300)
            self.assertNotIn("wake_ns", row)

    def test_exact_period_and_contradictions(self):
        gap = sample()
        gap["dispatch"]["order"] = None
        for wait, short in ((2666666, True), (2666667, False), (None, None)):
            row = describe(dict(gap, wait_ns=wait))
            self.assertIs(row["short_wait"], short)
        gap["dispatch"]["handoff_ns"]["delivery_step"] -= 1
        with self.assertRaises(ValueError):
            describe(gap)
        gap = sample()
        gap["dispatch"]["signals"]["preceding"]["cycle"] += 1
        with self.assertRaises(ValueError):
            describe(gap)

    def test_only_uniquely_owned_rises_within_the_actual_gap(self):
        gap = dict(sample(), xrun_delta=2)
        edge = dict(gap=0, prior=128, offset=128, wait_ns=1250, xrun_delta=2)
        steps = dict(edges=[edge])
        row = dict(cycle=12, gap=0, status="triggered", signal="previous", delta=1, wake_ns=None)
        track = dict(gaps=[gap], target_signals=dict(observations=[dict(row, gap=None), row]))
        attach(steps, track)
        self.assertEqual(edge["delivery"]["targets"], [
            dict(from_return=0, status="triggered", signal="previous", delta=1, wake_ns=None)])
        prior = gap["dispatch"]["signals"]["preceding"]
        prior.update(observed=12, wake_ns=None)
        attach(steps, track)
        self.assertEqual(edge["delivery"]["targets"][0]["notification"], "preceding")
        prior["wake_ns"] = 0
        with self.assertRaisesRegex(ValueError, "disagrees with packet timing"):
            attach(steps, track)
        prior["wake_ns"] = None
        for cycle in (10, 13):
            row["cycle"] = cycle
            with self.assertRaisesRegex(ValueError, "outside assigned gap"):
                attach(steps, track)
        track["target_signals"]["observations"] = []
        attach(steps, track)
        self.assertEqual(edge["delivery"]["targets"], [])
        attach(steps, dict(gaps=[gap]))
        self.assertNotIn("targets", edge["delivery"])

    def test_summary_includes_unavailable_and_uses_first_peak(self):
        from fixture_delivery import verify_summary
        unavailable = describe(dict(sample(), wait_ns=None))
        steps = dict(edges=[dict(packet=0), dict(gap=0, delivery=unavailable)])
        line = "system returning packets: 0 of 1 traced gaps with runnable wait below prior duration, 1 unavailable"
        self.assertEqual(verify_summary(line, "system", steps), dict(short=0, reached=0, unavailable=1))
        steps["edges"].extend(dict(gap=i, delivery=describe(sample())) for i in (1, 2))
        line = (line.replace("0 of 1", "2 of 3") + ", 0 of those short waits with handoff at least prior duration, "
                "peak dequeue to delivery 300 ns at gap 1 including 100 ns after dispatch")
        self.assertEqual(verify_summary(line, "system", steps)["gap"], 1)
        for invalid in ("", line+"\n"+line, line.replace("gap 1", "gap 2"), line.replace("100 ns", "200 ns")):
            with self.assertRaisesRegex(ValueError, "handoff trace"):
                verify_summary(invalid, "system", steps)
        self.assertEqual(verify_summary(line, "microphone", dict(edges=[]))["short"], 0)

    def test_join_only_unchanged_gap_rows(self):
        gap = dict(sample(), xrun_delta=1)
        steps = dict(edges=[dict(packet=3), dict(gap=0, prior=128, offset=128, wait_ns=1250, xrun_delta=1)])
        attach(steps, dict(gaps=[gap]))
        self.assertEqual(steps["edges"][1]["delivery"]["wake_ns"], 65)
        with self.assertRaises(ValueError):
            attach(steps, dict(gaps=[dict(gap, xrun_delta=None)]))
