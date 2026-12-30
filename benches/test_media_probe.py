import unittest
from unittest.mock import patch

from media_probe import check_flashes, check_aligned_pulses, check_sync, compare


def packet(time, data="sample"):
    return {"pts_time": time, "dts_time": time, "flags": "K__", "data_hash": data}


class PacketTests(unittest.TestCase):
    def test_common_shift_and_rounding_are_allowed(self):
        compare([[packet(0)], [packet(-0.021333)]], [[packet(0.021)], [packet(0)]])

    def test_audio_drift_is_not_a_common_shift(self):
        with self.assertRaisesRegex(ValueError, "pts_time"):
            compare([[packet(0)], [packet(0)]], [[packet(0.021)], [packet(0.031)]])

    def test_packet_loss_or_changed_payload_fails(self):
        with self.assertRaises(ValueError):
            compare([[packet(0)], [packet(0)]], [[packet(0)], []])
        with self.assertRaisesRegex(ValueError, "packet mismatch"):
            compare([[packet(0)]], [[packet(0, "different")]])


class FlashTests(unittest.TestCase):
    def test_two_white_frames_and_black_background(self):
        frames = (bytes([235]) * 144 + bytes([16]) * (29 * 144)) * 2
        check_flashes(frames)
        with self.assertRaisesRegex(ValueError, "frame 30"):
            check_flashes(frames[:30 * 144] + bytes(30 * 144))
        with self.assertRaisesRegex(ValueError, "frame 1"):
            check_flashes(frames[:144] + frames[:144] + frames[288:])
        with self.assertRaisesRegex(ValueError, "60 frames"):
            check_flashes(frames[144:])


    def test_windows_shifts_both_markers_without_changing_packet_counts(self):
        white, black = bytes([235]) * 144, bytes([16]) * 144
        shifted = (black + white + black * 28) * 2
        check_flashes(shifted, marker_shift=1)
        for invalid in (shifted + black, (white + black * 29) * 2, black * 60):
            with self.assertRaises(ValueError):
                check_flashes(invalid, marker_shift=1)
        pcm = [0.0] * (94 * 1024 * 2)
        for start in (1600, 49600):
            pcm[2*start:2*(start+480)] = [0.25] * 960
        check_aligned_pulses(pcm, 94)
        pcm[3200:4160:2] = [0.009462] * 480
        with self.assertRaises(ValueError):
            check_aligned_pulses(pcm, 94)


class LinuxTimingTests(unittest.TestCase):
    def test_only_the_leading_video_frame_shifts_both_flashes(self):
        white, black = bytes([235]) * 144, bytes([16]) * 144
        frames = (white + black * 29) * 2
        check_flashes(black + frames, lead_in=1)
        with self.assertRaisesRegex(ValueError, "frame 0"):
            check_flashes(frames + black, lead_in=1)

    def test_sixty_fps_keeps_two_black_frames_and_one_frame_per_flash(self):
        white, black = bytes([235]) * 144, bytes([16]) * 144
        frames = (white + black * 59) * 2
        check_flashes(black * 2 + frames, lead_in=2, fps=60)
        with self.assertRaisesRegex(ValueError, "frame 1"):
            check_flashes(black + frames + black, lead_in=2, fps=60)

    def test_both_channels_need_complete_aligned_pulses(self):
        samples = [0.0] * (96 * 1024 * 2)
        for first in (1600, 49600):
            samples[2 * first:2 * (first + 480)] = [0.25] * 960
        check_aligned_pulses(samples, 96)
        missing = samples.copy()
        missing[3200:4160:2] = [0.0] * 480
        for invalid in (samples[:-2], [0.0] * 64 + samples[:-64], missing):
            with self.assertRaises(ValueError):
                check_aligned_pulses(invalid, 96)


class NativeSyncTests(unittest.TestCase):
    @patch("builtins.print")
    @patch("media_probe.measure_sync")
    def test_native_signal_reports_both_channels_and_rejects_timing_failure(self, measure, output):
        metrics = dict(offset_ms=[0, 0], change_ms=0)
        measure.return_value = dict(presentation=dict(left=metrics, right=metrics), within_limits=True)
        check_sync("folder", "linux")
        measure.assert_called_once_with("folder", "linux", seconds=2, segment_seconds=300, fps=30)
        self.assertIn("left", output.call_args_list[0].args[0])
        self.assertIn("right", output.call_args_list[1].args[0])
        measure.return_value["within_limits"] = False
        with self.assertRaisesRegex(ValueError, "sync limits"):
            check_sync("folder", "windows")
        measure.assert_called_with("folder", "windows", seconds=2, segment_seconds=300, fps=30)
