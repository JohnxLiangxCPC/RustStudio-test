import unittest

from lite_preview_restart import lengths


def rows(second=512):
    return "\n".join(f"Preview lengths {attempt} {n} {n} {i} 256"
                     for attempt, n in [(1, 128), (2, second)] for i in range(12))


class PreviewRestart(unittest.TestCase):
    def test_restart_without_and_with_playback_change(self):
        for remove, period in [(False, 128), (True, 512)]:
            first, second = lengths(rows(period), remove)
            self.assertEqual((first["system"], first["microphone"]), (128, 128))
            self.assertEqual((second["system"], second["microphone"]), (period, period))
            self.assertEqual(second["readings"], 12)
            self.assertEqual(second["last_missing"], [11, 256])

    def test_require_both_inputs_and_every_reading(self):
        text = rows()
        for malformed in (text.split("\n", 1)[1], text + "\n" + text,
                          text.replace("2 512 512", "1 512 512", 1),
                          text.replace("2 512 512", "2 128 512", 1),
                          text.replace("2 512 512", "2 512 128", 1),
                          text.replace("0 256", "0 0", 1),
                          text.replace("5 256", "2 256", 1), rows(128)):
            with self.assertRaises(ValueError):
                lengths(malformed, True)
