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


class TerminalFilesTests(unittest.TestCase):
    def setUp(self):
        self.tail = dict(last_file="00002.mp4", start=47872, end=48128, frames=256)
        self.offsets = dict(restart=46528, left=dict(before=[-1440, -960, -480]), right=dict(before=[]))
        self.mix = dict(coverage=dict(mixed_frames=124800, preroll_frames=0),
                        ending_frames=dict(microphone=44160),
                        ending_publication=dict(microphone=dict(
                            published_frames=13760, outside_published_frames=30400,
                            range=dict(first=2, start=34112, last=2, end=47872))))

    def positions(self, left=720):
        from lite_aac_tail import terminal_files
        return terminal_files(self.mix, self.tail, self.offsets, dict(left=left, right=0))

    def test_gap_and_zero_run_share_one_endpoint(self):
        out = self.positions()
        self.assertEqual(out["zero_files"], dict(left=[dict(file="00002.mp4", start=33392, frames=720)], right=[]))
        self.assertEqual(out["microphone_files"], [dict(file="00002.mp4", start=34112, frames=13760)])
        self.assertEqual(out["zero_overlap"]["left"], dict(windows=1, weak_full=1, weak_partial=1, weak_outside=1))

    def test_zero_run_across_packet_cut(self):
        self.mix["ending_frames"]["microphone"] = 77760
        self.mix["ending_publication"]["microphone"] = dict(
            published_frames=47360, outside_published_frames=30400,
            range=dict(first=2, start=512, last=2, end=47872))
        self.assertEqual(self.positions()["zero_files"]["left"], [
            dict(file="00001.mp4", start=47920, frames=208), dict(file="00002.mp4", start=0, frames=512)])

    def test_wrong_file_padding_and_missing_publication(self):
        pub = self.mix["ending_publication"]["microphone"]
        for key, bad in (("first", 1), ("end", 48128), ("start", 34240)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                original = pub["range"][key]
                pub["range"][key] = bad
                self.positions()
            pub["range"][key] = original
        self.mix.pop("ending_publication")
        with self.assertRaises(ValueError):
            self.positions()

    def test_reject_uncapped_or_duplicate_counters(self):
        from lite_retry_schedule import copied_zeros
        with self.assertRaises(ValueError):
            self.positions(2401)
        row = ("Lite copied Before final gap  ·  Microphone  ·  left 720, right 0 consecutive zero frames "
               "(48 kHz, capped at 2400, before volume)\n")
        self.assertEqual(copied_zeros(row), dict(left=720, right=0))
        for text in ("", row+row, row.replace("Microphone", "System audio")):
            with self.assertRaises(ValueError):
                copied_zeros(text)

    def test_copy_requires_one_matching_range_on_the_correct_side(self):
        from lite_aac_tail import check_zero_location
        row = ("Lite copied Pre-gap silence  ·  Microphone  ·  Left  ·  "
               "720 frames in published MP4s, 0 outside  ·  "
               "00002.mp4 frame 33392 to 00002.mp4 frame 34112 (end excluded)\n")
        self.assertTrue(check_zero_location(row, self.positions()))
        self.assertFalse(check_zero_location("", self.positions(479)))
        for wrong in ("", row+row, row.replace("Left", "Right"), row.replace("00002", "00001"),
                      row.replace("34112", "34113"), row.replace("0 outside", "1 outside")):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                check_zero_location(wrong, self.positions())
        with self.assertRaises(ValueError):
            check_zero_location(row, self.positions(479))
