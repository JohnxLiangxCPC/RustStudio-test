"""Counter changes during a repeated clock remain distinct from neighboring samples."""
import unittest

from full_hd_schedule import attach, interval
from lite_paired_schedule import Timeline

MS = 1_000_000


def packet(name, offset=1000, wait=MS//2):
    return (f"{name} input return: 0 dequeue {offset} to {offset+10} ns, "
            f"delivery {offset+60} to {offset+70} ns from cycle\n"
            f"{name} gap buffer: 0 prior 128 frames held 100 ns, next dequeue 7999900 ns after return\n"
            f"{name} gap handoff: 0 prior producer 10 ns consumer 8 ns, next held 10 ns producer 20 ns consumer 30 ns\n"
            f"{name} gap dispatch: 0 elapsed 7999920 ns, CPU 20 ns, runnable wait {wait} ns, timeslices 1\n")


class PairedRecording(unittest.TestCase):
    def setUp(self):
        self.timeline = Timeline([(i*MS, i*MS+100, (10*i, 4*MS if i >= 33 else 0, i),
                                   (20*i, MS//2 if i >= 35 else 0, i)) for i in range(81)])
        self.points = [(0, MS, (0, 0, 0)), (79*MS, 80*MS, (1600, MS//2, 80))]
        self.text = ("system gap trace: 1 intervals, 0 omitted\n"
                     "system gap cycles: 1440 to 1824, missing 256 input frames\n"
                     "microphone gap trace: 0 intervals, 0 omitted\n"+packet("system"))
        self.window = dict(offset_ns=29*MS, span_ns=8*MS, steps=[dict(duration=128, elapsed_ns=5*MS)])
        self.broken = dict(repeat_details=[self.window], omitted_windows=0)
        self.tracks = dict(system=dict(gaps=[dict(prior_frames=128, wait_ns=MS//2)]), microphone=dict(gaps=[]))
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

    def test_adjacent_controls_use_the_measured_clock_endpoints(self):
        self.window.update(span=384, adjacent=dict(
            before=dict(offset_ns=21*MS, span_ns=8*MS, periods=3), after=None))
        row, = self.inspect()["repeats"]
        self.assertEqual(row["adjacent"]["before"], interval(self.timeline, MS, 79*MS, 22*MS, 30*MS, 128))
        self.assertIsNone(row["adjacent"]["after"])
        self.window["adjacent"]["before"]["offset_ns"] += 1
        with self.assertRaisesRegex(ValueError, "adjacent"):
            self.inspect()

    def test_exclude_overlapping_control_or_incomplete_history(self):
        self.tracks["microphone"]["gaps"].append(dict(prior_frames=128, wait_ns=0))
        self.text = self.text.replace("0 intervals", "1 intervals") + (
            "microphone gap cycles: 900 to 1200, missing 172 input frames\n"+packet("microphone", wait=0))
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

    def test_dequeue_and_counters_include_a_late_charge(self):
        self.text = self.text.replace(packet("system"), packet("system", 2*MS+1000))
        self.timeline = Timeline([(a, b, server, (cpu, MS//2 if i >= 40 else 0, i))
                                  for a, b, server, (cpu, _, i) in self.timeline.rows])
        result = self.inspect()
        row, = result["packets"]["system"]
        self.assertEqual(row["prior_ns"], [-5999000, -5998990])
        self.assertEqual(row["returning_ns"], [2001000, 2001010])
        self.assertEqual(row["samples_ns"][1], [2001010, 2001040])
        self.assertEqual(row["read"]["capture"], [MS//2, MS//2])
        self.assertEqual(row["dequeue"]["capture"], [MS//2, MS//2])
        self.assertEqual(row["through_driver_max_ns"], 0)
        self.assertEqual(row["after_driver_min_ns"], MS//2)

    def test_clock_disagreement_and_counter_mismatch_are_rejected(self):
        gap = self.tracks["system"]["gaps"][0]
        gap["dispatch"] = dict(callback_cycle_ns=[990, 1000], poll_ns=dict(first_to_input=7, input_to_dequeue=3))
        self.assertEqual(self.inspect()["packets"]["system"][0]["after_driver_min_ns"], 0)
        gap["dispatch"]["poll_ns"] = dict(callback_to_dequeue=11)
        with self.assertRaisesRegex(ValueError, "callback disagrees"):
            self.inspect()
        gap.pop("dispatch")
        gap["wait_ns"] = 1
        self.text = self.text.replace(packet("system"), packet("system", wait=1))
        with self.assertRaisesRegex(ValueError, "outside paired"):
            self.inspect()

    def test_before_sampling_or_missing_counters_do_not_imply_zero(self):
        self.text = self.text.replace(packet("system"), packet("system", -31*MS)).replace("input return", "pause return")
        row, = self.inspect()["packets"]["system"]
        self.assertIsNone(row["read"])
        self.assertNotIn("after_driver_min_ns", row)
        self.text = self.text.split("gap dispatch:")[0]+"gap dispatch: 0 unavailable\n"
        self.tracks["system"]["gaps"][0]["wait_ns"] = None
        self.assertNotIn("after_driver_min_ns", self.inspect()["packets"]["system"][0])

    def test_continuous_profile_and_independent_capture_cross_check(self):
        self.report = dict(cycles=self.tracks)
        self.assertNotIn("repeats", self.inspect())
        self.points[1] = (79*MS, 80*MS, (1600, 1, 80))
        with self.assertRaisesRegex(ValueError, "exceed recording"):
            self.inspect()
