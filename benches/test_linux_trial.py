import unittest

from linux_trial import markers


class LinuxTrial(unittest.TestCase):
    def test_first_and_last_pulse_and_independent_channels(self):
        grid = [1600 + i * 48000 for i in range(60)]
        right = grid.copy()
        right[30] -= 8
        self.assertEqual(markers(60, grid, [grid, right]), [0, 0.167])
        right[30] -= 1
        with self.assertRaises(ValueError):
            markers(60, grid, [grid, right])

    def test_missing_or_shifted_markers_fail(self):
        for flashes, channels in [([1600], [[1600], []]), ([1600], [[1600, 1600], [1600]]),
                                  ([1601], [[1601], [1601]]), ([1600], [[1600]])]:
            with self.assertRaises(ValueError):
                markers(1, flashes, channels)
