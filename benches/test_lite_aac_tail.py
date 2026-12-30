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


class WindowTests(unittest.TestCase):
    def offsets(self, gap, continuous, independent, *, saved=94400, packets=(47, 47)):
        from lite_aac_tail import weak_offsets
        audio = dict(windows=saved//480)
        for mode, rows in (("continuous", continuous), ("independent", independent)):
            audio[mode] = dict(microphone=dict(left=rows, right=[]))
        return weak_offsets(audio, packets, saved, gap)

    def test_adjacent_half_open_windows(self):
        out = self.offsets(960, [1, 2, 3], [1, 2, 3], saved=46400, packets=(47,))
        self.assertIsNone(out["restart"])
        self.assertEqual(out["left"]["before"], [-480])
        self.assertEqual(out["left"]["crossing"], [])
        self.assertEqual(out["left"]["inside"], 2)
        self.assertEqual(out["inside"], 94)
        self.assertEqual(out["right"]["inside"], 0)

    def test_partial_window_and_trailing_remainder(self):
        out = self.offsets(93900, [194, 195], [194, 195])
        self.assertEqual(out["left"]["before"], [-780])
        self.assertEqual(out["left"]["crossing"], [-300])
        self.assertEqual(out["inside"], 0)
        self.assertEqual(self.offsets(94399, [], [])["inside"], 0)

    def test_same_count_different_windows_around_restart(self):
        out = self.offsets(80000, [95, 96, 99], [97, 98, 100])
        self.assertEqual(out["restart"], 46528)
        self.assertEqual(out["left"]["changed_at_restart"], [46080, 46560, 47040, 47520])
        self.assertEqual(out["left"]["continuous_only"], [45600, 46080, 47520])
        self.assertEqual(out["left"]["independent_only"], [46560, 47040, 48000])

    def test_invalid_indices_and_lengths(self):
        for rows in ([1, 1], [2, 1], [-1], [True], [196]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                self.offsets(80000, [], rows)
        with self.assertRaises(ValueError):
            self.offsets(80000, [], [], packets=(47, 46))
