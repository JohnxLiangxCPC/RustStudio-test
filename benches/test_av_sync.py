from contextlib import nullcontext
from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import av_sync as sync
from av_markers import FRAME, RATE, Pulses
from macos_segments import Part as Edited
from windows_segments import Part


class SyncTests(unittest.TestCase):
    def test_keep_whole_packets_without_accumulating_rounding_per_cut(self):
        clock = sync.Timeline("windows", 7200, 300)
        for i in range(24):
            total = (300 * RATE * (i + 1) + 1023) // 1024
            part = Part("1080p30", 9000, total - clock.samples // 1024)
            clock.append(part, i == 23)
        self.assertEqual(clock.excess[:5], [0, 512, 0, 512, 0])
        self.assertEqual(clock.samples, RATE * 7200)
        cut = clock.starts[1]
        onsets = [cut - 1, cut, cut + 100, clock.starts[-1]]
        self.assertEqual(clock.presentation(onsets),
                         [cut - 1, 300 * RATE, 300 * RATE + 100, 6900 * RATE])

    def test_wrong_cut_or_mixed_profile_cannot_pass(self):
        for bad in [Part("720p30", 29, 46), Part("720p30", 30, 46),
                    Part("720p30", 30, 48), Part("1080p30", 30, 47)]:
            clock = sync.Timeline("windows", 12, 1)
            clock.append(Part("720p30", 30, 47), False)
            with self.assertRaises(ValueError):
                clock.append(bad, False)

    def test_windows_edits_preserve_presentation_through_a_late_idr(self):
        clock = sync.Timeline("windows", 3, 1)
        part = Edited("720p30", 31, 50, 1024, 576, (), ("a", "b", "c"))
        self.assertEqual(clock.append(part, False), (49600, 576))
        follow = Edited("720p30", 30, 50, 2496, 704, part.suffix, ())
        self.assertEqual(clock.append(follow, False), (48000, 704))
        self.assertEqual(clock.presentation([49599, 49600, 49601]), [49599, 49600, 49601])
        with self.assertRaisesRegex(ValueError, "edit policy"):
            clock.append(Part("720p30", 29, 45), True)
        with self.assertRaisesRegex(ValueError, "Linux"):
            sync.Timeline("linux", 3, 1).append(part, False)

    def test_edited_audio_uses_exactly_the_presented_samples(self):
        clock = sync.Timeline("macos", 12, 1)
        part = Edited("720p30", 30, 49, 2112, 64, (), ("a", "b", "c"))
        self.assertEqual(clock.append(part, False), (RATE, 64))
        follow = Edited("720p30", 30, 50, 3008, 192, part.suffix, ())
        self.assertEqual(clock.append(follow, False), (RATE, 192))
        self.assertEqual(clock.excess, [0, 0])
        with self.assertRaisesRegex(ValueError, "history"):
            clock.append(follow, False)
        for padding in (0, 64):
            channels = [Pulses(2), Pulses(2)]
            data = bytes(4 * RATE) + b"\xff\x7f" * 2 * padding
            sync.decode_audio(BytesIO(data), channels, RATE, 64)
            self.assertTrue(all(c.samples == RATE and not c.finish() for c in channels))

    @patch("av_sync.joined_aac")
    @patch("av_sync.stream_output")
    def test_joined_edited_decode_trims_only_initial_and_final_samples(self, stream, joined):
        clock = sync.Timeline("macos", 2, 1)
        part = Edited("720p30", 30, 49, 2112, 64, (), ("a", "b", "c"))
        clock.append(part, False)
        clock.append(Edited("720p30", 30, 50, 3008, 192, part.suffix, ()), True)
        packets = BytesIO()
        joined.return_value = nullcontext(packets)
        loud = b"\xff\x7f" * 2
        raw = loud * 2112 + bytes(4 * RATE * 2) + loud * 192
        files = ["a", "b"]
        stream.return_value = nullcontext(BytesIO(raw))
        channels = (Pulses(2), Pulses(2))
        sync.decode_joined(Path("."), files, clock, channels)
        self.assertEqual([c.finish() for c in channels], [[], []])
        joined.assert_called_once_with(Path("."), files, edited=True, timeout=None)
        self.assertIs(stream.call_args.kwargs["stdin"], packets)
        for bad in (raw[:400], raw[:-4], raw + bytes(4), raw + bytes(3072 * 4)):
            stream.return_value = nullcontext(BytesIO(bad))
            with self.assertRaises(ValueError):
                sync.decode_joined(Path("."), files, clock, (Pulses(2), Pulses(2)))

    @patch("av_sync.decode_joined")
    @patch("av_sync.windows_segments.inspect_packets")
    @patch("av_sync.decode")
    def test_single_decoder_shift_is_signed_per_channel_and_can_fail_verdict(self, decode, inspect, joined):
        def feed(path, video, channels, frames, audible, padding):
            video.onsets = [FRAME, FRAME + RATE]
            for channel in channels:
                channel.onsets = video.onsets.copy()

        decode.side_effect = feed
        inspect.return_value = Part("720p30", 61, 96)
        def feed_joined(directory, files, timeline, channels):
            channels[0].onsets = [FRAME - 5, FRAME + RATE + 1500]
            channels[1].onsets = [FRAME + 5, FRAME + RATE]

        joined.side_effect = feed_joined
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "00001.mp4").touch()
            original = sync.verify(root, "linux", 2, 300)
            joined.assert_not_called()
            self.assertNotIn("continuous_aac", original)
            result = sync.verify(root, "linux", 2, 300, continuous_aac=True)
            self.assertTrue(result["presentation"]["within_limits"])
            self.assertTrue(result["continuous_tracks"]["within_limits"])
            self.assertFalse(result["continuous_aac"]["left"]["within_30ms_change"])
            self.assertFalse(result["within_limits"])
            self.assertEqual(result["decoder_shift_ticks"], dict(left=[5, -1500], right=[-5, 0]))
            joined.side_effect = None
            bad = sync.verify(root, "linux", 2, 300, continuous_aac=True)
            self.assertEqual(set(bad["pulse_errors"]["continuous_aac"]), {"left", "right"})
            self.assertIsNone(bad["continuous_aac"])
            self.assertTrue(bad["presentation"]["within_limits"])
            self.assertFalse(bad["within_limits"])

    @patch("av_sync.decode_joined")
    @patch("av_sync.windows_segments.inspect_packets")
    @patch("av_sync.decode")
    def test_bad_independent_shape_keeps_the_other_decoder_without_passing(self, decode, inspect, joined):
        def feed(path, video, channels, frames, audible, padding):
            video.onsets = [FRAME, FRAME + RATE]
            channels[0].add([6000] * 240 + [0] * 120)
            channels[1].onsets = video.onsets.copy()

        def feed_joined(directory, files, timeline, channels):
            for channel in channels:
                channel.onsets = [FRAME, FRAME + RATE]

        inspect.return_value = Part("720p30", 61, 96)
        decode.side_effect = feed
        joined.side_effect = feed_joined
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "00001.mp4").touch()
            with self.assertRaisesRegex(ValueError, "unexpected pulse shape"):
                sync.verify(root, "linux", 2, 300)
            result = sync.verify(root, "linux", 2, 300, continuous_aac=True)
            self.assertTrue(result["continuous_aac"]["within_limits"])
            self.assertFalse(result["within_limits"])
            self.assertEqual(result["pulse_errors"], {"independent": {"left": "unexpected pulse shape at sample 0"}})
            for key in ("presentation", "continuous_tracks", "decoder_shift_ticks"):
                self.assertIsNone(result[key])
            # Structural decoder errors must still abort the entire verification.
            joined.side_effect = ValueError("short decoded audio")
            with self.assertRaisesRegex(ValueError, "short decoded audio"):
                sync.verify(root, "linux", 2, 300, continuous_aac=True)

    def test_missing_excess_and_truncated_pcm_fail(self):
        for size in [4 * RATE - 4, 4 * RATE + 1, 4 * (RATE + 65)]:
            with self.assertRaises(ValueError):
                sync.decode_audio(BytesIO(bytes(size)), (Pulses(2), Pulses(2)), RATE, 64)

    @patch("av_sync.windows_segments.inspect_packets")
    def test_never_accept_or_open_a_partial_or_missing_segment(self, inspect):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "00001.mp4").touch()
            for name in ["00002.partial.mp4", "00003.mp4"]:
                (root / name).touch()
                with self.assertRaises(ValueError):
                    sync.verify(root, "linux", 2, 1)
                (root / name).unlink()
            inspect.assert_not_called()

    @patch("av_sync.windows_segments.inspect_packets")
    @patch("av_sync.decode")
    def test_linux_priming_frame_is_counted_once(self, decode, inspect):
        def feed(path, video, channels, frames, audible, padding):
            video.onsets = [FRAME, FRAME + RATE]
            for channel in channels:
                channel.onsets = video.onsets.copy()

        decode.side_effect = feed
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "00001.mp4").touch()
            inspect.return_value = Part("720p30", 60, 94)
            with self.assertRaisesRegex(ValueError, "duration"):
                sync.verify(root, "linux", 2, 300)
            inspect.return_value = Part("720p30", 61, 96)
            result = sync.verify(root, "linux", 2, 300)
            self.assertTrue(result["within_limits"])
            self.assertEqual(result["frames"], 61)

    def test_linux_sixty_fps_places_two_lead_pictures_before_the_same_pulse(self):
        clock = sync.Timeline("linux", 2, 300, fps=60)
        self.assertEqual((clock.target, clock.step), (122, 800))
        with self.assertRaises(ValueError):
            clock.append(Part("720p30", 61, 96), True)
        with self.assertRaises(ValueError):
            clock.append(Part("720p60", 122, 95), True)
        self.assertEqual(clock.append(Part("720p60", 122, 96), True), (98304, 0))
        flashes = sync.Flashes(2, step=clock.step)
        for i in range(122):
            flashes.add(bytes([235 if i in (2, 62) else 16]) * sync.GRID)
        self.assertEqual(flashes.onsets, [1600, 49600])

    def test_fixed_rate_capture_rejects_sixty_fps(self):
        for platform in ("windows", "macos"):
            with self.assertRaises(ValueError):
                sync.Timeline(platform, 2, 300, fps=60)
