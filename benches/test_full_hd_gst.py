"""Unshifted AAC restart comparisons, including the one-picture final segment."""
from array import array
import unittest

from full_hd_gst import compare


class Playback(unittest.TestCase):
    def test_extra_frames_accumulate_only_in_the_raw_join(self):
        block = array("f", [1, -1]) * 1600
        tail = array("f", [0.25, 0.5])
        rows = compare([block+tail, block+tail, block], [1600]*3, block*3, block*3+tail)
        self.assertEqual([row["offset"] for row in rows], [0, 1, 2])
        self.assertEqual([row["raw_frames"] for row in rows], [1601, 1601, 1600])
        self.assertEqual([row["raw_peak"] for row in rows], [0, 1.5, 1.5])
        for row in rows:
            self.assertEqual((row["decoder_peak"], row["presented_peak"]), (0, 0))
            self.assertEqual(row["rms_ratio"], [1, 1])

    def test_decoder_difference_uses_full_segment_and_silent_reference_has_no_ratio(self):
        reference = array("f", [0, 1])*1600
        decoded = array("f", [0.5, 0.25])*1600
        decoded[-1] = -1
        row, = compare([decoded], [1600], reference, reference)
        self.assertEqual(row["decoder_peak"], 2)
        self.assertEqual(row["presented_peak"], .75)
        self.assertEqual(row["rms_ratio"], [None, .25])

    def test_incomplete_pcm_nonfinite_and_large_overrun_fail(self):
        block = array("f", [0, 0])*1600
        for bad in (block[:-1], block[:-2], block+block[:4], array("f", [float("nan")])+block[1:]):
            with self.assertRaises(ValueError):
                compare([bad], [1600], block, block)
        for parts in ([], [block, block]):
            with self.assertRaises(ValueError):
                compare(parts, [1600], block, block)
