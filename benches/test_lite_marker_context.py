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
