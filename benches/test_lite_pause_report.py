import unittest

from lite_pause_report import CASES, copied, decoded


class LitePauseReport(unittest.TestCase):
    def setUp(self):
        self.order = CASES["mic-first"]
        self.text = """Lite copied Input timestamp gaps  ·  System audio  ·  2 before mixing, widest 9600 frames  ·  1 without a discontinuity flag  ·  1 with a PipeWire stream pause
Lite copied Input timestamp gaps  ·  Microphone  ·  2 before mixing, widest 9600 frames  ·  0 without a discontinuity flag  ·  2 with a PipeWire stream pause  ·  1 with a PipeWire EMPTY flag
Lite system missing 9600 frames
Lite system longest 9600 frames from 24000
Lite microphone missing 19200 frames
Lite microphone longest 9600 frames from 4800"""
        self.report = copied(self.text, self.order)
        self.weak = {name: {side: [i for start in starts for i in range(start, start+20)]
                            for side in ("left", "right")}
                     for name, starts in [("system", [50]), ("microphone", [10, 90])]}

    def test_order_and_independent_gap_counts(self):
        self.assertEqual(self.report["system"]["marked"], 1)
        self.assertEqual(self.report["system"]["gaps"], 2)
        self.assertEqual(decoded(self.weak, 115, self.order, self.report),
                         [[10, 30], [50, 70], [90, 110]])

    def test_reject_bad_copy(self):
        for bad in (self.text.replace("1 with a PipeWire stream", "2 with a PipeWire stream"),
                    self.text.replace("2 before mixing", "1 before mixing"),
                    self.text.replace("Microphone", "System audio"),
                    self.text + "\nsystem gap trace: 1", self.text + "\n" + self.text):
            with self.assertRaises(ValueError):
                copied(bad, self.order)

    def test_unaffected_source(self):
        one = self.text.replace("  ·  1 with a PipeWire stream pause", "")
        self.assertEqual(copied(one, ["microphone"]*2)["system"]["marked"], 0)
        with self.assertRaises(ValueError):
            copied(self.text, ["microphone"]*2)

    def test_reject_partial_recovery_and_bad_mix_position(self):
        with self.assertRaisesRegex(ValueError, "stable stereo"):
            decoded(self.weak, 114, self.order, self.report)
        with self.assertRaisesRegex(ValueError, "wrong order"):
            decoded(self.weak, 115, sorted(self.order), self.report)
        self.report["system"]["start"] -= 961
        with self.assertRaisesRegex(ValueError, "longest"):
            decoded(self.weak, 115, self.order, self.report)

    def test_recovery_distinguishes_short_tail_from_weak_audio(self):
        with self.assertRaises(ValueError) as failure:
            decoded(self.weak, 114, self.order, self.report)
        self.assertIn("[110,114) of 114 bins, longest 4/5", str(failure.exception))
        self.assertIn("weak system L/R [0, 0], mic L/R [0, 0]", str(failure.exception))

    def test_recovery_excludes_adjacent_drops_and_counts_one_sided_loss(self):
        self.weak["microphone"]["left"].extend([34, 39, 44, 49, 49])
        self.weak["system"]["right"].append(35)
        with self.assertRaises(ValueError) as failure:
            decoded(self.weak, 115, self.order, self.report)
        self.assertIn("[30,50) of 115 bins, longest 4/5", str(failure.exception))
        self.assertIn("weak system L/R [0, 1], mic L/R [4, 0]", str(failure.exception))

    def test_recovery_reports_unstable_start(self):
        self.weak["system"]["left"].extend([3, 7])
        with self.assertRaises(ValueError) as failure:
            decoded(self.weak, 115, self.order, self.report)
        self.assertIn("[0,10) of 115 bins, longest 3/5", str(failure.exception))

    def test_both_channels_required_and_peer_must_continue(self):
        self.weak["system"]["right"].append(20)
        with self.assertRaisesRegex(ValueError, "other source"):
            decoded(self.weak, 115, self.order, self.report)
        self.weak["system"]["right"].clear()
        with self.assertRaisesRegex(ValueError, "count"):
            decoded(self.weak, 115, self.order, self.report)
