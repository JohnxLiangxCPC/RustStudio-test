import unittest
from unittest.mock import patch

import compact_gaps as compact
import full_hd_capture as hd


def fixture():
    lines = ["system input: 70 packets, forward gaps 66, widest 256 frames,",
             "system gap trace: 64 intervals, 2 omitted", "system gap positions: 64 from mix start",
             "Private gap tail system: 2 intervals, 0 omitted",
             "Private edge system: 64 65 30000 128 16484 16740 S L N",
             "Private edge system: 65 66 30256 256 16740 17124 L S N",
             "system raw gap runnable wait: below prior duration 65 gaps 8320 frames, "
             "at least prior duration 1 gaps 256 frames, unavailable 0 gaps 0 frames"]
    for i in range(64):
        lines.extend([f"system gap position: {i} starts {i*256} for 128 frames",
                      f"system gap cycles: {100+i*256} to {356+i*256}, missing 128 input frames",
                      f"system gap native: {i} packet {i+1} driver 256,",
                      f"system gap dispatch: {i} elapsed 100 ns, CPU 50 ns, runnable wait 3 ns, timeslices 2",
                      f"system gap buffer: {i} prior 128 frames held 10 ns, next dequeue 1 ns after return",
                      f"system gap handoff: {i} prior producer 0 ns consumer 0 ns, next held 1 ns "
                      "producer 0 ns consumer 0 ns"])
    return "\n".join(lines)


class CompactGaps(unittest.TestCase):
    def test_validate_wait_classes_and_boundary(self):
        text = fixture()
        def read(value):
            return compact.read_track(value, "system", dict(packets=70))
        rows, view = read(text)
        self.assertEqual(len(rows), 66)
        self.assertEqual(view["waits"]["reached"], dict(gaps=1, frames=256))
        self.assertEqual(view["waits"]["below"], dict(gaps=1, frames=128))
        for old, new in (("16484 16740", "16485 16740"), ("64 65 30000", "64 64 30000"),
                         ("16740 S", "16740 L"), ("65 66 30256", "66 66 30256"),
                         ("8320 frames", "8321 frames"), ("2 intervals, 0 omitted", "1 intervals, 1 omitted"),
                         ("16740 17124", f"16740 {2**64}")):
            with self.subTest(old=old), self.assertRaises(ValueError):
                read(text.replace(old, new))

    def test_unique_ownership_is_per_input_even_for_shared_mix_positions(self):
        owners = [[0], [64], [64, 65], [], [65], [66]]
        ranges = [dict(system=dict(gaps=g), frames=i) for i, g in enumerate(owners, 1)]
        ranges.append(dict(microphone=dict(gaps=[0]), frames=20))
        rows = [{}]*64 + [dict(wait_class=x) for x in "SLU"]
        self.assertEqual(compact.partition(ranges, "system", rows, 64),
                         dict(detailed=1, below=2, ambiguous=3, unmatched=4, reached=5, unavailable=6))

    def test_private_compact_review_cannot_satisfy_packet_clock_checks(self):
        opts = dict(compact_gap_tail=True, player_frames=128)
        for bad in (dict(packet_clocks_only=True), dict(trace_cycles=True), dict(capture_slice="native"),
                    dict(player_frames=None), dict(no_gap_trace=True), dict(temporary_player=128)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                hd.trial(None, None, None, None, {}, **(opts | bad))
        report = dict(input_sizes={}, capture={})
        with (patch.object(compact, "summarize", return_value={}), patch.object(hd, "verify_files"),
              patch.object(hd, "capture_schedule")):
            hd.finish_ordinary(report, None, (0, 1), packet_text="", compact=True)
        self.assertEqual(report["stage"], "compact coverage")
        self.assertNotIn("packet_clocks", report)
        self.assertFalse(report["profiler"])
