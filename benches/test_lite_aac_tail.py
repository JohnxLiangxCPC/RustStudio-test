import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from lite_aac_tail import copied_tails


def line(frames, number):
    return (f"Lite copied Published AAC extends {frames} stereo frames beyond the combined video duration. "
            f"Before sharing, review audio frames {48128-frames}..48128 of {number:05d}.mp4 "
            "(48000 Hz, end excluded).\n")


class TailTests(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.folders = [Path(root.name)/name for name in ("original", "retry")]
        for count, folder in enumerate(self.folders, 1):
            folder.mkdir()
            for index in range(1, count+1):
                (folder / f"{index:05d}.mp4").touch()
            (folder / f"{count+1:05d}.partial.mp4").touch()
        self.text = line(128, 1)+"Lite finished first attempt.\n"+line(256, 2)

    def check(self, text, counts=(47, 47, 47)):
        tracks = [dict(streams=[dict(codec_name="h264", nb_read_packets="30"),
                                dict(codec_name="aac", nb_read_packets=str(n))]) for n in counts]
        with patch("lite_aac_tail.probe", side_effect=tracks) as probe:
            result = copied_tails(self.folders, text, long_retry=True)
            self.assertEqual([c.args[0].name for c in probe.call_args_list],
                             ["00001.mp4", "00001.mp4", "00002.mp4"])
            return result

    def test_local_positions_and_single_lead(self):
        first, second = self.check(self.text)
        self.assertEqual(first, dict(frames=128, last_file="00001.mp4", start=48000, end=48128))
        self.assertEqual(second, dict(frames=256, last_file="00002.mp4", start=47872, end=48128))

    def test_stale_missing_duplicate_and_global_positions(self):
        for wrong in ("", line(128, 1), line(256, 1), line(256, 2)*2,
                      line(256, 2).replace("47872..48128", "96000..96256")):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                self.check(self.text.replace(line(256, 2), wrong))

    def test_wrong_cut_with_right_total(self):
        with self.assertRaises(ValueError):
            self.check(self.text, (47, 46, 48))

    def test_unconfirmed_second_file(self):
        (self.folders[1]/"00002.mp4").rename(self.folders[1]/"00002.partial.mp4")
        with self.assertRaises(ValueError):
            self.check(self.text)
