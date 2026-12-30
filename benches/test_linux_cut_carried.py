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

    def test_trimmed_output_must_match_exactly_in_length(self):
        from linux_cut_carried import trimmed_comparison

        expected = array("f", [0., .2, 0., .3])
        ordinary = array("f", [.1, .2, 0., .3, .4, .5])
        row = trimmed_comparison(ordinary, expected, expected)
        self.assertEqual(row["differences"], dict(count=1, first=0, last=0))
        self.assertEqual(row["filtered_peak"], [0., 0.])
        for short in (expected[:-1], expected[:-2], ordinary, array("f", [0, 0, 0, float("nan")])):
            with self.assertRaisesRegex(ValueError, "coverage"):
                trimmed_comparison(ordinary, short, expected)
        with self.assertRaisesRegex(ValueError, "mismatch"):
            trimmed_comparison(ordinary, ordinary[:4], expected)

    def test_mpv_edit_uses_absolute_exclusive_end(self):
        from linux_cut_players import mpv_edit

        self.assertIn("start_sample=2944:end_sample=14144", mpv_edit(2944, 11200)[1])
        for leading, length in ((-1, 11200), (3073, 48000), (0, 0), (False, 48000)):
            with self.assertRaisesRegex(ValueError, "window"):
                mpv_edit(leading, length)
