"""Player output must match each edit at the exact published positions."""
from array import array
import unittest

from linux_cut_players import compare, differences, peaks, trim_history
from linux_cut_audio import recovery_windows


class Players(unittest.TestCase):
    def setUp(self):
        self.row = dict(captured_frames=42, audio_packets_by_file=[47, 21],
                        edits=[dict(frames=48000, leading=0, padding=128),
                               dict(frames=20800, leading=2944, padding=832)],
                        audio_trace=dict(restart=46400, ranges=[], recovery=[]))
        self.a = array("f", [0.0, 0.0]) * 48000
        self.b = array("f", [0.0, 0.0]) * 20800
        self.b[0] = .25
        self.b[255] = -.5
        self.pcm = dict(continuous=self.a + self.b + array("f", [.75, .75]) * 832)

    def test_raw_join_retains_the_extra_frame(self):
        result = compare(self.row, self.pcm, [self.a + array("f", [1., 0.]), self.b])
        self.assertEqual(result["raw_first_window_peak"], [.75, .5])
        self.assertEqual(result["carried_peak"], [0, 0])
        self.assertEqual(result["first_window_peak"], [0, 0])
        self.assertEqual([f["extra"] for f in result["files"]], [1, 0])

    def test_missing_or_invalid_stereo_samples(self):
        for part in (self.b[:-1], self.b[:-2], self.b + array("f", [0.0]) * 1666,
                     self.b + array("f", [0.0, float("nan")])):
            with self.assertRaisesRegex(ValueError, "invalid playback"):
                compare(self.row, self.pcm, [self.a, part])
        with self.assertRaises(ValueError):
            peaks(self.a, self.b, 20800, 1)

    def test_carried_samples_and_last_sample_are_checked(self):
        for position in (0, 255, -1):
            part = self.b[:]
            part[position] = .75
            result = compare(self.row, self.pcm, [self.a, part])
            self.assertFalse(result["matched"])
            self.assertEqual(result["files"][1]["differences"]["first"], (position % len(part)) // 2)

    def test_recovery_inside_carried_samples(self):
        trace = self.row["audio_trace"]
        trace["ranges"] = [dict(start=44000, frames=2464)]
        trace["recovery"] = recovery_windows(self.row, trace, dict(independent=self.pcm["continuous"], **self.pcm))
        result = compare(self.row, self.pcm, [self.a, self.b])
        check, = result["recovery"]
        self.assertEqual(check["end"], 46464)
        self.assertEqual(check["peak"], [0, 0])
        self.assertIsNone(check["delay"]["both"])

    def test_wrong_presentation_basis_fails(self):
        self.row["audio_trace"]["restart"] = 46528
        with self.assertRaisesRegex(ValueError, "invalid reference"):
            compare(self.row, self.pcm, [self.a, self.b])

    def test_both_channels_count_once_and_include_the_last_frame(self):
        self.assertEqual(differences([.1, .1, 0, 0, 0, -.1], [0] * 6), dict(count=2, first=0, last=2))

    def test_history_replay_preserves_the_carry(self):
        for n in (1, 2, 3):
            raw = array("f", [1., 1.]) * (1024 * n - 128) + self.b + array("f", [1., 1.]) * 832
            self.assertEqual(trim_history(raw, n, 128, 20800), self.b)
            with self.assertRaises(ValueError):
                trim_history(raw, n, 128, 20800 + 833)

    def test_mpv_full_track_applies_per_file_edits_and_rejects_one_extra_frame(self):
        from pathlib import Path
        from unittest.mock import call, patch
        from linux_cut_players import full_track_parts

        folder = Path("clips")
        with patch("linux_cut_players.mpv", side_effect=[self.a, self.b]) as reader:
            self.assertEqual(list(full_track_parts(folder, self.row["edits"])), [self.a, self.b])
            self.assertEqual(reader.call_args_list, [call(folder / "00001.mp4", edit=(0, 48000)),
                                                     call(folder / "00002.mp4", edit=(2944, 20800))])
        with patch("linux_cut_players.mpv", return_value=self.a + array("f", [0., 0.])):
            with self.assertRaisesRegex(ValueError, "mpv edit"):
                list(full_track_parts(folder, self.row["edits"]))
