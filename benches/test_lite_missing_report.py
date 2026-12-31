import unittest

from lite_missing_report import comparison


class MixCounts(unittest.TestCase):
    def test_missing_blocks_and_unsubmitted_suffix(self):
        line = ("Lite copied Incomplete 10 ms blocks  ·  Microphone  ·  1 missing 1–239 frames, "
                "2 missing 240–359, 3 missing 360–479, 4 entirely missing (before volume, may include unsaved audio)")
        bins = dict(under_half=[1], under_three_quarters=[1], under_three_quarters_center=[1],
                    at_least_three_quarters_center=[3], full=[3])
        tones = dict(system=dict(loss_positions=dict(frames=0, bins={})),
                     microphone=dict(loss_positions=dict(frames=3001, bins=bins)))
        inputs = dict(system=dict(missing=0), microphone=dict(missing=3481))
        result = comparison(line, inputs, tones)
        self.assertEqual(result["system"]["reported"], [0]*4)
        self.assertEqual(result["microphone"],
                         dict(reported=[1, 2, 3, 4], submitted=[1, 2, 3, 3], extra_frames=480))
        for bad in ["", line+"\n"+line, line.replace("Microphone", "System audio"),
                    line.replace("4 entirely", "3 entirely"), line.replace("2 missing", "1 missing")]:
            with self.assertRaises(ValueError):
                comparison(bad, inputs, tones)
        inputs["microphone"]["missing"] -= 1
        with self.assertRaises(ValueError):
            comparison(line, inputs, tones)
