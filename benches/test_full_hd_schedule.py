"""Counter changes during a repeated clock remain distinct from neighboring samples."""
import unittest

from full_hd_schedule import attach, interval
from lite_paired_schedule import Timeline

MS = 1_000_000


class PairedRecording(unittest.TestCase):
    def setUp(self):
        self.timeline = Timeline([(i*MS, i*MS+100, (10*i, 4*MS if i >= 33 else 0, i),
                                   (20*i, MS//2 if i >= 35 else 0, i)) for i in range(81)])
        self.points = [(0, MS, (0, 0, 0)), (79*MS, 80*MS, (1600, MS//2, 80))]
        self.text = ("system gap trace: 1 intervals, 0 omitted\n"
                     "system gap cycles: 1440 to 1824, missing 256 input frames\n"
                     "microphone gap trace: 0 intervals, 0 omitted\n")
        self.window = dict(offset_ns=29*MS, span_ns=8*MS, steps=[dict(duration=128, elapsed_ns=5*MS)])
        self.broken = dict(repeat_details=[self.window], omitted_windows=0)
        self.tracks = dict(system=dict(gaps=[dict(prior_frames=128)]), microphone=dict(gaps=[]))
        self.report = dict(discontinuity=dict(unaligned=self.broken), packets=self.tracks)

    def inspect(self):
        attach(self.report, self.timeline, self.points, self.text)
        return self.report["paired_workers"]

    def test_charges_inside_repeat_and_before_first_duplicate(self):
        data = self.inspect()
        w, = data["repeats"]
        self.assertEqual(w["whole"]["pair"], "long_short")
        self.assertEqual(w["initial"]["inner"]["server"][1], 4*MS)
        self.assertEqual(w["whole"]["inner"]["capture"][1], MS//2)
        self.assertEqual(w["before"]["pair"], "short_short")
        self.assertEqual(w["after"]["pair"], "short_short")
        self.assertEqual(data["gaps"]["system"][0]["pair"], "long_short")
        self.assertEqual(data["gaps"]["microphone"], [])

    def test_exclude_overlapping_control_or_incomplete_history(self):
        self.tracks["microphone"]["gaps"].append(dict(prior_frames=128))
        self.text = self.text.replace("0 intervals", "1 intervals") + (
            "microphone gap cycles: 900 to 1200, missing 172 input frames\n")
        w, = self.inspect()["repeats"]
        self.assertIsNone(w["before"])
        self.assertIsNotNone(w["after"])
        self.broken["omitted_windows"] = 1
        self.assertIsNone(self.inspect()["repeats"][0]["after"])

    def test_unobserved_and_boundary_charges_are_not_zero(self):
        self.assertIsNone(interval(self.timeline, MS, 79*MS, MS, 8*MS, 128, 1))
        value = interval(self.timeline, MS, 79*MS, 33*MS, 39*MS, 128, 100)
        self.assertEqual(value["pair"], "unknown_short")
        self.assertEqual(value["inner"]["server"][1], 0)
        self.assertEqual(value["outer"]["server"][1], 4*MS)

    def test_continuous_profile_and_independent_capture_cross_check(self):
        self.report = dict(cycles=self.tracks)
        self.assertNotIn("repeats", self.inspect())
        self.points[1] = (79*MS, 80*MS, (1600, 1, 80))
        with self.assertRaisesRegex(ValueError, "exceed recording"):
            self.inspect()
