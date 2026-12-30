import unittest

from lite_pause_retry import interrupted
from lite_pause_report import marker_counts


class LitePauseRetry(unittest.TestCase):
    def setUp(self):
        self.weak = {
            "microphone": {s: list(range(26, 44))+list(range(72, 96)) for s in ("left", "right")},
            "system": {"left": [], "right": []},
        }

    def test_original_needs_a_return_before_the_terminal_loss(self):
        self.assertEqual(interrupted(self.weak, 96, "microphone"), [[26, 44], [72, 96]])
        self.weak["microphone"]["right"] = list(range(26, 44))
        with self.assertRaises(ValueError):
            interrupted(self.weak, 96, "microphone")

    def test_recovery_must_be_stereo(self):
        self.weak["system"]["right"] = list(range(47, 69))
        with self.assertRaisesRegex(ValueError, "stable tones"):
            interrupted(self.weak, 96, "microphone")

    def test_peer_must_remain_audible(self):
        self.weak["system"]["left"] = [84]
        with self.assertRaisesRegex(ValueError, "other input"):
            interrupted(self.weak, 96, "microphone")

    def test_reject_early_end(self):
        with self.assertRaisesRegex(ValueError, "terminal"):
            interrupted(self.weak, 98, "microphone")

    def test_saved_and_archived_are_independent(self):
        text = """Lite archived Input timestamp gaps  ·  System audio  ·  0 before mixing, widest 0 frames  ·  0 matched
Lite archived Input timestamp gaps  ·  Microphone  ·  1 before mixing, widest 9216 frames  ·  1 with a PipeWire stream pause
Lite copied Input timestamp gaps  ·  Microphone  ·  0 before mixing, widest 0 frames  ·  0 matched
Lite copied Input timestamp gaps  ·  System audio  ·  1 before mixing, widest 9216 frames  ·  1 with a PipeWire stream pause"""
        self.assertEqual(marker_counts(text, ["microphone"], "archived")["microphone"]["marked"], 1)
        self.assertEqual(marker_counts(text, ["system"], "copied")["microphone"]["marked"], 0)
        for bad in [text.replace("copied", "archived"), text.replace("archived", "copied"), text+text]:
            with self.assertRaises(ValueError):
                marker_counts(bad, ["microphone"], "archived")
        with self.assertRaises(ValueError):
            marker_counts(text, ["microphone"], "copied")
