"""Require independent native pulse checks even when one container fails."""
from pathlib import Path
import unittest
from unittest.mock import patch

from media_probe import check_pulse_levels, verify_native


def stereo(first=0):
    pcm = [0.0] * (94 * 1024 * 2)
    for start in (first, first + 48000):
        pcm[2*start:2*(start+480)] = [0.25] * 960
    return pcm


class NativePulses(unittest.TestCase):
    @patch("builtins.print")
    def test_report_both_seconds_after_an_initial_weak_channel(self, output):
        pcm = stereo()
        pcm[0:960:2] = [0.009314] * 480
        pcm[2*(48000+1600)+1] = -0.021
        with self.assertRaisesRegex(ValueError, "left at second 0, right at second 1"):
            check_pulse_levels(pcm, 0, "00001.mp4")
        lines = [call.args[0] for call in output.call_args_list]
        self.assertEqual(len(lines), 4)
        self.assertIn("left second=0 pulse=0.009314", lines[0])
        self.assertIn("right second=1 pulse=0.250000 quiet=0.021000", lines[-1])

    @patch("builtins.print")
    def test_one_frame_lead_and_exact_thresholds(self, output):
        pcm = stereo(1600)
        pcm[3200:4160] = [0.1] * 960
        pcm[2*(1600+1440)] = 0.02
        check_pulse_levels(pcm, 1600, "shared.flv")
        with self.assertRaises(ValueError):
            check_pulse_levels(pcm, 0, "shared.flv")
        for sample in (float("nan"), float("inf"), -float("inf")):
            pcm[3200] = sample
            with self.assertRaisesRegex(ValueError, "non-finite"):
                check_pulse_levels(pcm, 1600, "shared.flv")

    @patch("media_probe.compare")
    @patch("media_probe.check_native_files")
    @patch("media_probe.verify")
    def test_both_file_failures_survive_without_comparing_incomplete_tracks(self, verify, files, compare):
        verify.side_effect = [ValueError("weak"), ValueError("loud")]
        with self.assertRaisesRegex(ValueError, "00001.mp4.*weak.*shared.flv.*loud"):
            verify_native(Path("trial"), "windows")
        self.assertEqual([call.args[0].name for call in verify.call_args_list], ["00001.mp4", "shared.flv"])
        compare.assert_not_called()

    @patch("media_probe.check_native_files")
    @patch("media_probe.verify")
    def test_successful_flv_cannot_hide_failed_mp4(self, verify, files):
        verify.side_effect = [ValueError("weak"), [[], []]]
        with self.assertRaisesRegex(ValueError, "weak"):
            verify_native(Path("trial"), "windows", with_lead=True)
        self.assertEqual([call.kwargs["marker_shift"] for call in verify.call_args_list], [1, 1])
