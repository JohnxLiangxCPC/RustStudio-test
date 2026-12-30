import unittest

from lite_pause_edges import boundary, link_offsets, pause_edge
from worker_trace_pair import NODES


def cycles(visible):
    return [dict(stamp=i*10_000_000, sequence=40+i, duration=480,
                 inputs={NODES[0]: 2} if i in visible else {})
            for i in range(1, 6)]


class PauseEdges(unittest.TestCase):
    def test_visible_interior_can_precede_or_follow_absence(self):
        for i, side in [(2, "before"), (4, "after"), (3, "between")]:
            clocks = cycles([1, i, 5])
            result = boundary(clocks, 480, 2400, 480, 1440, 1920, "system")
            self.assertEqual(result["visible"], [dict(offset=(i-2)*480, frames=480, side=side)])
            self.assertEqual(result["absent_frames"], 960)
            self.assertEqual(result["xruns"], 0)
        result = boundary(cycles([1, 5]), 480, 2400, 480, 1440, 1920, "system")
        self.assertEqual(result["visible"], [])
        self.assertEqual(result["absent_frames"], 1440)

    def test_do_not_force_alignment_or_count_a_missing_endpoint(self):
        for prior, width, driver in [(240, 1680, 1920), (480, 1441, 1920), (480, 1440, None)]:
            result = boundary(cycles([5]), 480, 2400, prior, width, driver, "system")
            self.assertIsNone(result["visible"])
            self.assertIsNone(result["xruns"])
            self.assertEqual(result["outside"], 1)

    def test_no_interpolation_for_sequence_or_clock_faults(self):
        for field in ("sequence", "stamp", "duration"):
            clocks = cycles([1, 5])
            clocks[2][field] += 1000000
            with self.assertRaises(ValueError):
                boundary(clocks, 480, 2400, 480, 1440, 1920, "system")

    def test_command_times_use_packet_clock_and_preserve_right_first(self):
        off = dict(FR=(9_000_000, 12_000_000), FL=(12_000_000, 15_000_000))
        on = dict(FR=(36_000_000, 42_000_000), FL=(43_000_000, 53_000_000))
        ticks = cycles([1, 4, 5])
        got = link_offsets(ticks, 480, 2400, "system", [off, on])
        self.assertEqual(got["unlink"]["FR"], [-1_000_000, 2_000_000])
        self.assertEqual(got["relink"]["FL"], [33_000_000, 43_000_000])
        self.assertEqual(got["interior_ns"], [30_000_000])
        self.assertEqual(got["next_ns"], 40_000_000)
        for bad in [[on, off], [off, dict(reversed(on.items()))], [off, dict(on, FR=(1, 44_000_000))]]:
            with self.assertRaises(ValueError):
                link_offsets(ticks, 480, 2400, "system", bad)

    def test_native_cause_and_copied_width_must_agree(self):
        report = dict(gaps=1, marked=1, widest=1440, pause_frames=1440)
        text = """system gap trace: 1 intervals, 0 omitted
system gap cycles: 480 to 2400, missing 1440 input frames
system gap position: 0 starts 4000 for 1440 frames
system gap buffer: 0 prior 480 frames held 10 ns, next dequeue 39999990 ns after return
system gap handoff: 0 prior producer 3 ns consumer 2 ns, next held 10 ns producer 5 ns consumer 4 ns
system gap native: 0 packet 11 driver 1920, available 1 to 0, discontinuity false to true, reasons none to pause, empty none"""
        clocks = cycles([1, 4, 5])
        records = []
        for t in clocks:
            records.append(dict(type="clock", nsec=t["stamp"]))
            if t["inputs"]:
                records.append(dict(type="follower", name=NODES[0], xrun_count=2, status="not-triggered"))
        result = pause_edge(text, "system", report, clocks, records)
        self.assertEqual(result["delivery_ns"], 40_000_004)
        self.assertEqual(result["dequeue_ns"], 40_000_000)
        self.assertEqual(result["followers"][1], [1440, "not_triggered", None])
        for bad in (text.replace("0 omitted", "1 omitted"), text.replace("to pause", "to header"),
                    text.replace("to 2400", "to 2401"), text.replace("4000 for 1440", "4000 for 1441")):
            with self.assertRaises(ValueError):
                pause_edge(bad, "system", report, clocks, records)
        with self.assertRaises(ValueError):
            pause_edge(text, "system", dict(report, pause_frames=1000), clocks, records)
