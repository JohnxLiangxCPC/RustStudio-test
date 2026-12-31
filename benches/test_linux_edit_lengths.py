import unittest
from array import array
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace

from linux_edit_lengths import compare, layout, mpv_onset


class Lengths(unittest.TestCase):
    def test_keep_excess_distinct_from_shift(self):
        ref = array("f", [1, 2, 3, 4]).tobytes()
        self.assertEqual(compare(array("f", [1, 2, 3, 4, 5, 6]), ref, 0),
                         dict(extra=1, length_ok=False, matches=True))
        self.assertEqual(compare(array("f", [3, 4, 1, 2, 5, 6]), ref, 1),
                         dict(extra=1, length_ok=True, matches=False))
        self.assertEqual(compare(array("f", [1, 2]), ref, 1),
                         dict(extra=-1, length_ok=False, matches=False))

    def test_marker_delay_separate_from_padding(self):
        reference = array("f", [0, 0, 0, -0.2, 0, 0])
        delayed = array("f", [0]*128)+reference+array("f", [0]*896)
        self.assertEqual(mpv_onset(delayed, reference, 3, 448),
                         dict(trimmed=1, default=65, shift=64, shifted_matches=True,
                              remaining_tail=448, padding=448))
        delayed[133] = 0.1
        self.assertFalse(mpv_onset(delayed, reference, 3, 448)["shifted_matches"])
        self.assertFalse(mpv_onset(reference[2:], reference, 3, 0)["shifted_matches"])

    def test_missing_marker(self):
        with self.assertRaisesRegex(ValueError, "no initial"):
            mpv_onset(array("f", [0, 0]), array("f", [0.2, 0]), 1, 0)

    def test_partial_frames(self):
        with self.assertRaises(ValueError):
            compare(array("f", [1]), bytes(8), 0)
        with self.assertRaises(ValueError):
            compare(array("f", [1, 2]), bytes(4), 0)

    @patch("linux_edit_lengths.inventory", return_value=([Path("a")], None))
    @patch("linux_edit_lengths.inspect_packets")
    def test_reject_late_cut(self, inspect, inventory):
        inspect.return_value = SimpleNamespace(frames=9002)
        with self.assertRaisesRegex(ValueError, "keyframe"):
            layout(Path("."), 600)

    @patch("linux_edit_lengths.inventory", return_value=([Path("a"), Path("b")], None))
    @patch("linux_edit_lengths.inspect_packets")
    def test_first_idr_includes_linux_lead(self, inspect, inventory):
        common = dict(profile="1080p30", suffix=(1, 2, 3), packets=14065)
        inspect.side_effect = [
            SimpleNamespace(**common, frames=9001, leading=0, padding=960),
            SimpleNamespace(**common, frames=9000, leading=2112, padding=448, prefix=(1, 2, 3))]
        _, edits = layout(Path("."), 600)
        self.assertEqual([e["frames"] for e in edits], [14_401_600, 14_400_000])
