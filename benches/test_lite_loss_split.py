import unittest

from lite_loss_split import loss_split


class LossSplitTests(unittest.TestCase):
    def setUp(self):
        self.mix = dict(coverage=dict(mixed_frames=2400, preroll_frames=0),
                        missing={"System": 400, "Microphone": 1200, "Both inputs": 300},
                        ending_frames=dict(system=0, microphone=1100))
        self.text = """Interrupted deliveries: 1 submitted pictures
system mix losses: 2 spans
system mix loss: 0 for 100 frames, observed
system mix loss: 1500 for 300 frames, unseen
microphone mix losses: 3 spans
microphone mix loss: 200 for 100 frames, observed
microphone mix loss: 1300 for 300 frames, observed
microphone mix loss: 1600 for 800 frames, unseen
System input loss (stereo frames): 200 in published MP4s, 200 outside
Microphone input loss (stereo frames): 400 in published MP4s, 800 outside
Simultaneous input loss (stereo frames): 100 in published MP4s, 200 outside"""

    def test_exact_cut_and_merged_microphone_tail(self):
        out = loss_split(self.text, self.mix, 1600)
        self.assertEqual(out["either"], dict(saved=500, outside=800))
        self.assertEqual(out["other_microphone"], dict(saved=100, outside=0))
        self.assertEqual(out["both"], dict(saved=100, outside=200))

    def test_unknown_classification_still_has_exact_positions(self):
        start = self.text.index("system mix losses:")
        stop = self.text.index("microphone mix losses:")
        ranges = ("system mix losses: unavailable\nsystem mix ranges: 2 spans\n"
                  "system mix range: 0 for 100 frames\nsystem mix range: 1500 for 300 frames\n")
        text = self.text[:start]+ranges+self.text[stop:]
        self.assertEqual(loss_split(text, self.mix, 1600)["system"], dict(saved=200, outside=200))

    def test_reject_wrong_side_of_cut_bounds_and_incomplete_evidence(self):
        for text in (self.text.replace("200 in published MP4s, 200", "201 in published MP4s, 199"),
                     self.text.replace("100 in published MP4s, 200", "0 to 100 in published MP4s, 200 to 300"),
                     self.text.replace("system mix losses: 2 spans", "system mix losses: unavailable"),
                     self.text.split("Simultaneous")[0], self.text+self.text):
            with self.subTest(text=text), self.assertRaises(ValueError):
                loss_split(text, self.mix, 1600)
        self.mix["ending_frames"]["microphone"] -= 1
        with self.assertRaises(ValueError):
            loss_split(self.text, self.mix, 1600)

    def test_only_system_loss_outside_does_not_make_a_saved_system_gap(self):
        text = self.text.replace("system mix loss: 0 for", "system mix loss: 1900 for")
        text = text.replace("1900 for 100 frames, observed\nsystem mix loss: 1500 for 300 frames, unseen",
                            "1600 for 300 frames, unseen\nsystem mix loss: 1900 for 100 frames, observed")
        text = text.replace("200 in published MP4s, 200", "0 in published MP4s, 400")
        text = text.replace("100 in published MP4s, 200", "0 in published MP4s, 400")
        self.mix["missing"]["Both inputs"] = 400
        self.assertEqual(loss_split(text, self.mix, 1600)["system"], dict(saved=0, outside=400))
