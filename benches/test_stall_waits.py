import unittest

from stall_profile import verify_waits


class RelativeWaits(unittest.TestCase):
    def setUp(self):
        self.row = dict(system=dict(timing=True, jumps=4,
                                    edges=[dict(wait_ns=ns) for ns in (32000000, None, 10000000, 20000000)],
                                    intervals_ns=[(1024,), (128,), (240,), (480,)]),
                        microphone={})
        self.summary = ("System audio capture worker runnable wait measured at 3 of 4 traced gaps (4 total). "
                        "Peak 32000000 ns at gap 0. Wait reached one packet period in 3 measured intervals.\n")
        self.peak = ("System audio largest wait relative to packet duration at traced gap 2 "
                     "(10000000 ns runnable wait, prior packet 240 frames). "
                     "Check CPU contention and compare with encoding paused.")

    def test_earliest_relative_peak_is_independent_of_absolute_peak(self):
        verify_waits("", self.summary + self.peak, self.row)
        for bad in ("", self.peak.replace("gap 2", "gap 0"), self.peak.replace("240 frames", "480 frames"),
                    self.peak.replace("gap 2", "gap 3"), self.peak+"\n"+self.peak):
            with self.assertRaises(ValueError):
                verify_waits("", self.summary + bad, self.row)

    def test_relative_peak_requires_the_right_input_and_stderr(self):
        with self.assertRaises(ValueError):
            verify_waits(self.peak, self.summary + self.peak, self.row)
        with self.assertRaises(ValueError):
            verify_waits("", self.summary + self.peak + "\n" + self.peak.replace("System audio", "Microphone"),
                         self.row)

    def test_no_relative_hint_for_a_sub_period_wait(self):
        self.row["system"] = dict(timing=True, jumps=1, edges=[dict(wait_ns=10666666)], intervals_ns=[(512,)])
        summary = ("System audio capture worker runnable wait measured at 1 of 1 traced gaps (1 total). "
                   "Peak 10666666 ns at gap 0. Wait reached one packet period in 0 measured intervals.\n")
        verify_waits("", summary, self.row)
        with self.assertRaises(ValueError):
            verify_waits("", summary + self.peak, self.row)
