"""Clock decisions are paired by delivery order, independent of PCM coverage."""
from collections import Counter
import unittest

from clock_rejections import annotate, correlate, rejected


class RejectionTests(unittest.TestCase):
    sizes = dict(packets=9, rejected_frames=256, min_frames=128, max_frames=128)
    text = """system: 400/500 aligned frames, rejected 2, latest rate unavailable
system clock rejections: 2 retained, 0 omitted, 0 omitted frames
system clock rejection: packet 3 starts -64 for 128 frames, cycle 48000, steps start 0 cycle 0, reasons none, empty none
system clock rejection: packet 4 starts 192 for 128 frames, cycle 48256, steps start 256 cycle 256, reasons empty_sized, empty 1 chunks 128 frames at -128
system gap trace: 1 intervals, 0 omitted
system gap cycles: 48000 to 48256, missing 128 input frames
system gap native: 0 packet 4 driver 256, available 1 to 1"""
    track = dict(gaps=[dict(start=64, frames=128, prior_frames=128)],
                 losses=[dict(start=64, frames=100), dict(start=180, frames=16)])

    def test_duplicate_tick_and_empty_span_do_not_imply_lost_packet(self):
        report = annotate(self.text, "system", self.sizes, self.track, Counter({48000: 3}), 47900, 49000)
        a, b = report["rows"]
        self.assertEqual((a["observations"], a["cycle_step"], a["mix_overlap"]), (3, 0, 0))
        self.assertEqual(a["neighbors"], [dict(gap=0, role="prior")])
        self.assertEqual(b["neighbors"], [dict(gap=0, role="returning")])
        self.assertEqual((b["observations"], b["mix_overlap"], b["empty"]["mix_overlap"]), (0, 4, 112))
        self.assertNotIn("cycle", a)
        self.assertNotIn("cycle", b)

    def test_boundaries_and_other_track_are_independent(self):
        text = self.text + """
microphone: 500/500 aligned frames, rejected 0, latest rate unavailable
microphone clock rejections: 0 retained, 0 omitted, 0 omitted frames
microphone gap trace: 0 intervals, 0 omitted"""
        sizes = dict(system=self.sizes, microphone=self.sizes | dict(rejected_frames=0))
        tracks = dict(system=self.track, microphone=dict(gaps=[], losses=[]))
        records = [dict(type="clock", nsec=n) for n in (10**9, 1005333333, 1005333333)]
        result = correlate(text, sizes, tracks, records, 10**9, 2*10**9)
        self.assertEqual([row["observations"] for row in result["system"]["rows"]], [None, 2])
        self.assertEqual(result["microphone"]["rows"], [])

    def test_malformed_counts_steps_or_gap_links_fail_closed(self):
        for old, new in [("rejected 2", "rejected 1"), ("packet 4 starts", "packet 3 starts"),
                         ("packet 4 starts", "packet 9 starts"), ("192", "193"),
                         ("128 frames, cycle", "127 frames, cycle"), ("256 cycle 256", "256 cycle 0"),
                         ("48000 to", "48001 to"), ("steps start 0 cycle 0", "steps unavailable"),
                         ("empty_sized", "none"), ("2 retained", "1 retained"), ("0 omitted frames", "1 omitted frames")]:
            with self.subTest(change=new), self.assertRaises(ValueError):
                annotate(self.text.replace(old, new), "system", self.sizes, self.track, Counter(), 1, 50000)
        with self.assertRaises(ValueError):
            rejected(self.text, "system", self.sizes | dict(rejected_frames=128))

    def test_omitted_rejections_remain_unlocated(self):
        header = ("system: 0/0 aligned frames, rejected 65, latest rate unavailable\n"
                  "system clock rejections: 64 retained, 1 omitted, 128 omitted frames\n")
        rows = "\n".join(f"system clock rejection: packet {i} starts 0 for 128 frames, cycle 1, "
                         "steps start 0 cycle 0, reasons none, empty none" for i in range(1, 65))
        sizes = self.sizes | dict(packets=66, rejected_frames=65*128)
        entries, summary = rejected(header+rows, "system", sizes)
        self.assertEqual(len(entries), 64)
        self.assertEqual(summary, dict(omitted=1, omitted_frames=128))
        with self.assertRaises(ValueError):
            rejected(header+rows, "system", sizes | dict(packets=65))
