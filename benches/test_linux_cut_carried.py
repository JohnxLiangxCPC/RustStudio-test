from array import array
import unittest

from linux_cut_carried import CUT, CARRIED, measure


class Carried(unittest.TestCase):
    def test_first_middle_and_last_position(self):
        for offset in (0, 64, 127):
            end = CUT + offset
            pcm = array("f", [0, 0]) * end + array("f", [.25, -.125]) * CARRIED
            result = measure(pcm, pcm, offset)
            self.assertEqual(result["ratio"], [1., 1.])
            self.assertEqual(result["carried_peak"], [0., 0.])
            shifted = array("f", [0, 0]) + pcm[:-2]
            with self.assertRaisesRegex(ValueError, "waveform"):
                measure(shifted, pcm, offset)

    def test_bad_offset_missing_sample_and_silence(self):
        reference = array("f", [0, 0]) * CUT + array("f", [.25, .25]) * CARRIED
        for offset in (-1, 128):
            with self.assertRaisesRegex(ValueError, "inside"):
                measure(reference, reference, offset)
        with self.assertRaisesRegex(ValueError, "incomplete"):
            measure(reference[:-1], reference, 0)
        silent = array("f", [0, 0]) * (CUT + CARRIED)
        with self.assertRaisesRegex(ValueError, "contrast"):
            measure(silent, silent, 0)
        with self.assertRaisesRegex(ValueError, "amplitude"):
            measure(silent, reference, 0)
