"""Counterexamples for the recovered Linux recording verifier."""
from pathlib import Path
import tempfile
import unittest

from pipewire_retry_recording import align, dropout, input_gap, inventory, packet_pair, retry_report, schedule


def output(fps):
    return f"""Retry requires the original PipeWire microphone.
Software preflight: first
Recording interrupted: PipeWire microphone stopped delivering audio
Retry after {fps+1} submitted frames, up to 3 s.
Software preflight: second
Playout start: 10.000 ms of common audio lead applied, first deadline in {40+1000/fps:.3f} ms
Playout wake: {3*fps} slots, mean 0.010 ms late, 0 over 1/{fps} s, peak 1.000 ms at slot 4 (before poll 0.000 ms late, audio poll 3.540 ms, video drain 0.000 ms)
Audio at peak wake: slot 4, lock 0.010 ms, wait 3.000 ms (budget 4.000 ms), drain 0.530 ms
system: 144000/144000 aligned frames, missing 0
microphone: 143990/144000 aligned frames, missing 10
Both inputs missing: 0 stereo frames
Source pictures: {3*fps} submitted, repeats 0
Recovery completed separately."""


class Retry(unittest.TestCase):
    def test_rates_and_partial_second(self):
        for fps in (30, 60):
            row = retry_report(output(fps), fps)
            self.assertEqual((row["remaining"], row["submitted"], row["microphone"]), (3, fps+1, 10))

    def test_inconsistent_reports(self):
        for old, new in [("up to 3", "up to 4"), ("73.333", "66.667"), ("wake: slot 4", "wake: slot 7"),
                         ("3.540", "1.100"), ("missing: 0", "missing: 1"), ("143990", "144000"),
                         ("1/30", "1/60"), ("90 slots", "89 slots"), ("second", "Retry after ")]:
            with self.subTest(old=old), self.assertRaises(ValueError):
                retry_report(output(30).replace(old, new), 30)

    def test_partial_is_never_counted_as_published(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "00001.mp4"
            first.touch()
            self.assertEqual(inventory(root, False), [first])
            (root / "00002.partial.mp4").touch()
            self.assertEqual(inventory(root, True), [first])
            with self.assertRaises(ValueError):
                inventory(root, False)
            (root / "00004.mp4").touch()
            with self.assertRaises(ValueError):
                inventory(root, True)


class PacketEdges(unittest.TestCase):
    def setUp(self):
        self.text = """microphone gap offsets: widest input 44800, longest missing 44803 frames from mix start
microphone widest graph gap: length 480 driver 1920 cycle 1920 timestamp 1920
microphone input: 10 packets, forward gaps 1, widest 1440 frames, overlaps 0
microphone gap trace: 1 intervals, 0 omitted
microphone gap position: 0 starts 44800 for 1440 frames
microphone gap cycles: 480 to 2400, missing 1440 input frames
microphone gap buffer: 0 prior 480 frames held 40 ns, next dequeue 40000000 ns after return
microphone gap handoff: 0 prior producer 5 ns consumer 10 ns, next held 40 ns producer 6 ns consumer 20 ns"""
        self.gap = dict(start=44803, length=1440)
        self.ticks = [dict(stamp=i*10000000+1, duration=480, inputs={} if i in (2, 3)
                           else {"ruststudio-mic": i}) for i in range(7)]

    def test_match_relative_cycle_and_delivery(self):
        raw = input_gap(self.text, self.gap)
        self.assertEqual(raw["overlap"], 1437)
        pair = packet_pair(self.text, raw, self.ticks)
        self.assertEqual(pair, dict(interior=3, visible=[3], absent_frames=960, outside=0,
                                    endpoints=[True, True], xruns=4,
                                    dequeue_ns=40000040, delivery_ns=40000051))
        self.ticks[1]["inputs"] = {}
        pair = packet_pair(self.text, raw, self.ticks)
        self.assertIsNone(pair["xruns"])
        self.assertEqual(pair["outside"], 1)

    def test_incomplete_cycles_and_stale_reports(self):
        raw = input_gap(self.text, self.gap)
        for i in (1, 2, 5):
            with self.subTest(i=i), self.assertRaises(ValueError):
                packet_pair(self.text, raw, self.ticks[:i]+self.ticks[i+1:])
        with self.assertRaises(ValueError):
            packet_pair(self.text, raw, self.ticks[:2]+self.ticks[1:])
        with self.assertRaises(ValueError):
            packet_pair(self.text.replace("starts 44800", "starts 44802"), raw, self.ticks)
        with self.assertRaises(ValueError):
            input_gap(self.text.replace("widest 1440", "widest 1441"), self.gap)


class Scheduling(unittest.TestCase):
    def setUp(self):
        self.points = [(i, i, (i*2, i, i)) for i in (0, 3, 5, 8)]
        self.graph = {"Dummy-Driver": (4, 0), "ruststudio-system": (8, 3), "ruststudio-mic": (9, 4)}
        self.records = []
        for i in range(9):
            self.records.extend([dict(type="clock", nsec=i, rate="1/48000", id=4, duration=512),
                                 dict(type="driver", id=4),
                                 dict(type="follower", name="ruststudio-system", id=8, xrun_count=2)])
            if i != 4:
                self.records.append(dict(type="follower", name="ruststudio-mic", id=9,
                                         xrun_count=i//2))

    def test_keep_counter_edges_across_absence(self):
        result = schedule(self.records, self.graph, self.points, True)
        self.assertEqual(result["worker"][1], [2, 4, 2, 2])
        self.assertEqual(result["microphone"]["xruns"], [1, 1, 2])
        self.assertEqual(result["microphone"]["absent_frames"], 512)
        self.assertEqual(result["system"]["xruns"], [0, 0, 0])
        with self.assertRaises(ValueError):
            schedule(self.records, self.graph, self.points, False)

    def test_resets_and_changed_node(self):
        with self.assertRaises(ValueError):
            schedule(self.records, self.graph, self.points[::-1], True)
        for key, value in [("xrun_count", 0), ("id", 20)]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                schedule(self.records[:-1]+[dict(self.records[-1], **{key: value})],
                         self.graph, self.points, True)


class Relink(unittest.TestCase):
    def setUp(self):
        self.gap = dict(start=44800, length=5760)
        self.audio = dict(windows=200)
        for mode in ("independent", "continuous"):
            self.audio[mode] = dict(system=dict(left=[], right=[]),
                                    microphone=dict(left=list(range(93,106)), right=list(range(93,106))))

    def test_exclude_partial_edges_and_find_first_five_strong_windows(self):
        self.audio["independent"]["system"]["left"] = [109]
        result = align(self.audio, self.gap)
        self.assertTrue(result["crosses_cut"])
        self.assertEqual(result["inside"], 11)
        self.assertEqual(result["continuous"]["recovered_after"], 320)
        self.assertEqual(result["independent"]["recovered_after"], 2240)

    def test_wrong_speaker_and_stale_counts_are_detected(self):
        self.audio["continuous"]["microphone"]["right"] = []
        with self.assertRaises(ValueError):
            align(self.audio, self.gap)
        text = """Retry after 60 submitted frames
microphone: 90240/96000 aligned frames, missing 5760, longest 5760 frames
microphone gap offsets: widest input 44800, longest missing 44800 frames from mix start
microphone missing frames: expired 0, holes 3360, underrun 2400
microphone late after underrun: 60 frames, behind cursor"""
        report = dict(microphone=5760, remaining=2)
        self.assertEqual(dropout(text, report)["late"], 60)
        with self.assertRaises(ValueError):
            dropout(text.replace("60 frames, behind", "2401 frames, behind"), report)


if __name__ == "__main__":
    unittest.main()
