from pathlib import Path
import tempfile
import unittest

from linux_trial import MODES, append_tracks, markers, segments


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

    def test_rotation_rebases_each_track_on_its_own_duration(self):
        packet = dict(pts_time="0", dts_time="0", data_hash="sample")
        joined = [[packet] * 30, [packet] * 47]
        append_tracks(joined, [[packet], [packet]], MODES["720p30"])
        self.assertEqual(joined[0][-1]["pts_time"], 1.0)
        self.assertEqual(joined[1][-1]["dts_time"], 47 * 1024 / 48000)
        self.assertEqual(packet["pts_time"], "0")

    def test_partial_or_missing_segment_does_not_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "00002.mp4").touch()
            with self.assertRaises(ValueError):
                segments(root)
            (root / "00001.mp4").touch()
            self.assertEqual(len(segments(root)), 2)
            (root / "shared.partial.flv").touch()
            with self.assertRaises(ValueError):
                segments(root)
