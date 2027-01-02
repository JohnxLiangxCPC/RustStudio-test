"""The same +128 timestamp offset can have several independent components."""
import unittest

from fixture_steps import explain, readings
import test_numbered_blocks as fixture


class Timing(unittest.TestCase):
    source = fixture.LabelledBlocks
    runs = """system fixture steps: 4 runs, 0 packets omitted
system fixture step: 1 256 - 0 0 64 32 32
system fixture step: 1 128 256 256 256 64 32 32
system fixture step: 1 128 128 128 128 64 32 32
system fixture step: 1 256 256 256 256 64 32 32"""
    text = source.text+"\n"+runs
    gap = dict(source.track["gaps"][0], driver_step=256)

    def analyze(self, text, driver=256):
        return explain(text, "system", self.source.sizes, dict(gaps=[dict(self.gap, driver_step=driver)]),
                       self.source.decisions)["edges"]

    def test_cycle_or_latency_release(self):
        join, leave = self.analyze(self.text)
        self.assertEqual((join["packet"], join["offset"]), (1, 0))
        self.assertEqual((leave["cycle_extra"], leave["delay"], leave["offset"]), (128, 0, 128))
        self.assertEqual((leave["source_skip"], leave["inside_skip"]), (0, 128))
        self.assertTrue(leave["accepted"])
        self.assertIsNone(leave["xrun_delta"])
        text = self.text.replace("384 to 640", "384 to 512").replace("packet 3 driver 256", "packet 3 driver 128")
        text = text.replace("1 256 256 256 256 64 32 32", "1 256 128 128 256 0 0 0")
        edge = self.analyze(text, 128)[1]
        self.assertEqual((edge["cycle_extra"], edge["queue"], edge["buffer"], edge["delay"]), (0, 64, 32, 32))

    def test_source_skip_and_opposing_changes_with_no_timestamp_gap(self):
        text = self.text.replace("128 2 256", "128 1 256\nsystem labelled block: 128 1 512")
        text = text.replace("0 unsupported, 4 runs", "0 unsupported, 5 runs")
        edge = self.analyze(text)[1]
        self.assertEqual((edge["packet"], edge["source_skip"], edge["offset"]), (2, 128, 0))
        text = self.text.replace("1 128 128 128 128 64 32 32", "1 128 - 128 128 128 32 -32")
        edge = self.analyze(text)[1]
        self.assertEqual((edge["driver"], edge["queue"], edge["delay"]), (None, -64, 64))

    def test_wrong_or_truncated_evidence(self):
        for a, b in (("0 packets omitted", "1 packets omitted"), ("4 runs, 0 packets", "5 runs, 0 packets"),
                     ("1 256 - 0", "1 256 - 1"), ("1 256 - 0", "2 256 - 0"),
                     ("1 128 128", "999999 128 128"), ("1 128 128", "1 256 128"),
                     ("64 32 32", "64 32 33"), ("384 to 640", "384 to 641"),
                     ("1 256 256 256", "1 256 255 256"), ("1 128 128", "1 128 18446744073709551616")):
            with self.subTest(field=a), self.assertRaises(ValueError):
                self.analyze(self.text.replace(a, b, 1))

    def test_independent_snapshots_require_matching_depth_even_for_equal_deltas(self):
        text = self.text.replace("available 1 to 1", "available 1 to 1, discontinuity false to false")
        text += """
system gap buffer: 0 prior 128 frames held 40 ns, next dequeue 105 ns after return
system gap queues: 1 intervals (available/queued buffers/queued size/resampler frames)
system gap queue: 0 prior 1/1/64/32, next 1/1/64/32, successor unavailable"""
        result = explain(text, "system", self.source.sizes, dict(gaps=[self.gap]), self.source.decisions)
        self.assertEqual(result["verified_snapshots"], 1)
        for wrong in ("1/1/0/32", "1/1/64/31"):
            bad = text.replace("1/1/64/32", wrong)
            with self.assertRaisesRegex(ValueError, "snapshots"):
                self.analyze(bad)

    def test_successor_matches_clock_queue_and_admission(self):
        from fixture_steps import Reading, attach_successors
        text = """system gap successors: 1 intervals
system gap successor: 0 after 128 frames offset 0, cycle 128, driver 128
system gap queues: 1 intervals (available/queued buffers/queued size/resampler frames)
system gap queue: 0 prior 0/1/0/0, next 1/2/128/0, successor 0/1/0/32
system post-gap packets: 1 intervals
system post-gap packet: 0 packet 1 clock accepted, successor clock accepted, prior producer 4 ns, next return 70 ns, next dispatch 90 ns, elapsed 79 ns, CPU 3 ns, runnable wait 0 ns, timeslices 1"""
        trace = [Reading(128, None, 0, 0, 0, 0, 0), Reading(128, 256, 256, 256, 128, 0, -128),
                 Reading(128, 128, 128, 128, 0, 32, -32)]

        def read(lines, terminal=False):
            edge = dict(packet=1, prior=128, offset=128, cycle=256, driver=256)
            admitted = dict(returning=dict(accepted=True))
            if not terminal:
                admitted["following"] = dict(accepted=True)
            attach_successors(lines, "system", dict(min_frames=128, max_frames=128), [(0, 256)],
                              trace[:2 if terminal else 3], [edge], [admitted])
            return edge["dequeues"]

        result = read(text)
        self.assertEqual(result["queues"]["successor"]["buffered_frames"], 32)
        self.assertEqual(result["post"]["scheduler"]["runnable_wait_ns"], 0)
        for old, new in (("cycle 128", "cycle 127"), ("driver 128", "driver 256"),
                         ("offset 0", "offset 1"), ("0/1/0/32", "0/1/0/31"),
                         ("successor clock accepted", "successor clock rejected")):
            with self.subTest(old=old), self.assertRaises(ValueError):
                read(text.replace(old, new))
        last = text.replace("after 128 frames offset 0, cycle 128, driver 128", "unavailable")
        last = last.replace("0/1/0/32", "unavailable").split("successor clock")[0]
        result = read(last+"successor clock unavailable, unavailable", terminal=True)
        self.assertIsNone(result["successor"])
        self.assertIsNone(result["queues"]["successor"])

    def test_microphone_control_with_compressed_steps(self):
        text = """microphone fixture steps: 2 runs, 0 packets omitted
microphone fixture step: 1 256 - 0 0 0 0 -256
microphone fixture step: 3 256 256 256 256 0 0 -256
microphone size changes: 0 retained, 0 omitted
microphone gap trace: 0 intervals, 0 omitted"""
        sizes = dict(packets=4, raw=1024, min_frames=256, max_frames=256, size_changes=0)
        self.assertEqual(explain(text, "microphone", sizes, dict(gaps=[]), {}), dict(packets=4, edges=[]))
        with self.assertRaises(ValueError):
            readings(text, "microphone", dict(sizes, raw=768))
