import unittest

from full_hd_return_order import summarize


def gap(signal, low, delay):
    order = dict(scheduled_ns=0, return_input_ns=signal, exit_ns=[low, low+10],
                 dequeue_ns=[low+delay, low+delay+10])
    returning = dict(cycle=12, exit_minus_signal_ns=[low-signal, low+10-signal])
    return dict(start=480, frames=128, shared_frames=128, prior_frames=128,
                aligned=True, before=10, returning=12, driver_step=256,
                dispatch=dict(order=order, signals=dict(returning=returning)))


class ReturnOrder(unittest.TestCase):
    def setUp(self):
        self.system = gap(130, 100, 70)
        self.mic = gap(90, 110, 40)
        self.take = dict(stage="complete", capture=dict(both=128),
                         cycles=dict(system=dict(gaps=[self.system]), microphone=dict(gaps=[self.mic])))

    def test_closed_bounds_and_signal_between_exit_and_dequeue(self):
        row, = summarize(self.take)["matched"]
        self.assertEqual(row["system_exit_vs_mic"], "overlap")
        self.assertEqual(row["system_dequeue_vs_mic"], "after")
        self.assertEqual(row["signal_vs_exits"], ["after", "before"])
        self.assertEqual(row["signal_vs_first_dequeue"], ["before", "before"])

    def test_first_dequeue_can_precede_the_other_signal(self):
        self.take["cycles"]["system"]["gaps"] = [gap(160, 170, 30)]
        row, = summarize(self.take)["matched"]
        self.assertEqual(row["system_exit_vs_mic"], "after")
        self.assertEqual(row["signal_vs_exits"][0], "overlap")
        self.assertEqual(row["signal_vs_first_dequeue"][0], "overlap")
        self.take["cycles"]["system"]["gaps"] = [gap(161, 170, 30)]
        row, = summarize(self.take)["matched"]
        self.assertEqual(row["signal_vs_first_dequeue"][0], "after")

    def test_never_impute_missing_times_from_the_peer(self):
        order = self.mic["dispatch"]["order"]
        del order["return_input_ns"], order["exit_ns"]
        row, = summarize(self.take)["matched"]
        self.assertIsNone(row["system_exit_vs_mic"])
        self.assertEqual(row["signal_vs_exits"], [None, None])
        self.assertEqual(row["signal_vs_first_dequeue"], ["before", None])

    def test_incomplete_mixer_or_clock_coverage(self):
        for changes in (dict(start=479), dict(shared_frames=127), dict(aligned=False),
                        dict(before=11, returning=13), dict(prior_frames=256)):
            self.take["cycles"]["microphone"]["gaps"] = [dict(self.mic, **changes)]
            self.assertEqual(summarize(self.take)["unmatched"], 128)
        self.take["cycles"]["microphone"]["gaps"] = [self.mic]
        self.take["discontinuity"] = {}
        self.assertFalse(summarize(self.take)["matched"])

    def test_reject_inconsistent_reference_or_totals(self):
        order = self.mic["dispatch"]["order"]
        for key, value in (("scheduled_ns", 1), ("return_input_ns", 20), ("exit_ns", [1, 0]),
                           ("dequeue_ns", [80, 90]), ("dequeue_ns", [150, 151])):
            old = order[key]
            order[key] = value
            with self.assertRaises(ValueError):
                summarize(self.take)
            order[key] = old
        self.take["capture"]["both"] = 127
        with self.assertRaises(ValueError):
            summarize(self.take)
