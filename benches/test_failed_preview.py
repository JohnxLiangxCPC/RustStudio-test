import unittest

from failed_preview import copied_loss


class FailedPreviewTests(unittest.TestCase):
    prefix = "Failed preview system loss (frames): "

    def test_only_last_copy_counts_and_can_include_more_loss(self):
        text = "Preview check\n" + self.prefix + "8 488 600\n"
        self.assertEqual(copied_loss(text), dict(before_frames=8, observed_frames=488, copied_frames=600))

    def test_no_fresh_loss_or_stale_copy(self):
        for values in ("1000 1000 2000", "8 487 487", "0 480 479", f"0 480 {2**64}"):
            with self.subTest(values=values), self.assertRaises(ValueError):
                copied_loss(self.prefix + values)

    def test_require_one_complete_copy(self):
        line = self.prefix + "0 480 480\n"
        for text in ("", line + line, self.prefix + "0 480", line.strip() + " private"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                copied_loss(text)

    def test_microphone_loss_cannot_be_inferred_from_the_system_route(self):
        line = self.prefix + "0 480 1024"
        with self.assertRaises(ValueError):
            copied_loss(line, "microphone")
        with self.assertRaises(ValueError):
            copied_loss(line, "unknown")
        mic = line.replace("system", "microphone").replace("1024", "44201")
        self.assertEqual(copied_loss(mic, "microphone")["copied_frames"], 44201)
