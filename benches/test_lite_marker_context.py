import math
import unittest

from recording_content import (ALTERNATE_MIC, LEAD_IN, MARKER_LIMIT, SHORT,
                               marker_context, stereo_windows)


def example(jump):
    pcm = [0.0]*(2*LEAD_IN)
    for n in range(3*SHORT):
        phase = math.tau*n/48000
        system = .125*math.sin(660*phase)
        mic = .125*math.sin(ALTERNATE_MIC*phase)
        if jump and n >= SHORT+SHORT//2:
            system = -system
        pcm.extend((system+mic, mic))
    return pcm


class MarkerContext(unittest.TestCase):
    def test_edges_and_other_channel(self):
        pcm = example(False)
        a = marker_context(pcm, 0, 1, 3*SHORT)
        self.assertIsNone(a[0])
        self.assertLess(a[1][1], MARKER_LIMIT)
        self.assertGreater(a[1][2], .1)
        self.assertIsNone(marker_context(pcm, SHORT, 1, 2*SHORT)[2])
        stereo_windows(pcm, [0, SHORT, 2*SHORT], microphone_marker=ALTERNATE_MIC)

    def test_system_phase_jump_can_cross_the_exclusion_threshold(self):
        # This signal has no original microphone. The existing strict rejection
        # must still fire, even when a sudden playback change is plausible.
        pcm = example(True)
        a, b, c = marker_context(pcm, SHORT, 0, 3*SHORT)
        self.assertLess(max(a[0], c[0]), MARKER_LIMIT)
        self.assertGreater(b[0], MARKER_LIMIT)
        with self.assertRaisesRegex(ValueError, "unexpected 440 Hz microphone on left at frame 480") as error:
            stereo_windows(pcm, [0, SHORT, 2*SHORT], microphone_marker=ALTERNATE_MIC, presented_frames=3*SHORT)
        self.assertEqual(error.exception.__notes__, [f"Adjacent 440/660/1160 Hz levels: {[a, b, c]}"])

    def test_paired_window_uses_actual_packet_cut_and_correct_channel(self):
        from lite_pause_retry import paired_marker
        sizes = [47*1024, 48*1024]
        frames = sum(sizes)-LEAD_IN-96
        pcm = [0.0]*(2*sum(sizes))
        other = pcm.copy()
        other[2*(LEAD_IN+47_520+1)+1] = .2

        def pair(offset, channel="left"):
            return paired_marker(pcm, other, sizes, frames, offset, channel)

        self.assertEqual(pair(47_520)["restart_frames"], 32)
        self.assertTrue(pair(47_520)["same_pcm"])
        self.assertFalse(pair(47_520, "right")["same_pcm"])
        self.assertEqual(pair(47_552)["restart_frames"], 0)
        self.assertEqual(pair(46_528)["restart_frames"], SHORT)
        self.assertEqual(pair(46_048)["restart_frames"], 0)
        self.assertIsNone(pair(frames-SHORT)["continuous_levels"][2])
        with self.assertRaises(ValueError):
            pair(frames-SHORT+1)

    def test_threshold_error_retains_exact_frame_and_side(self):
        from recording_content import MarkerExcess
        with self.assertRaises(MarkerExcess) as failure:
            stereo_windows(example(True), [SHORT], microphone_marker=ALTERNATE_MIC, presented_frames=3*SHORT)
        self.assertEqual((failure.exception.offset, failure.exception.channel), (SHORT, "left"))

    def test_wider_frequency_spacing_keeps_strict_microphone_gate(self):
        for leak in (False, True):
            samples = [0.0]*(2*LEAD_IN)
            for n in range(3*SHORT):
                phase = math.tau*n/48000
                system = .125*math.sin(2640*phase) if n >= SHORT+SHORT//2 else 0
                mic = .125*math.sin(ALTERNATE_MIC*phase)
                value = system+mic+(.05*math.sin(440*phase) if leak else 0)
                samples.extend((value, value))
            def decode():
                return stereo_windows(samples, [0, SHORT, 2*SHORT], microphone_marker=ALTERNATE_MIC,
                                      system_hz=2640, presented_frames=3*SHORT)
            if leak:
                with self.assertRaisesRegex(ValueError, "unexpected 440 Hz"):
                    decode()
            else:
                self.assertEqual(decode()["left"]["system"], "011")
                self.assertEqual(decode()["right"]["microphone"], "111")
