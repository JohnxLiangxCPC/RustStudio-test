import unittest
from array import array
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace

from linux_edit_lengths import compare, layout


class Lengths(unittest.TestCase):
    def test_keep_excess_distinct_from_shift(self):
        ref = array("f", [1, 2, 3, 4]).tobytes()
        self.assertEqual(compare(array("f", [1, 2, 3, 4, 5, 6]), ref, 0),
                         dict(extra=1, length_ok=False, matches=True))
        self.assertEqual(compare(array("f", [3, 4, 1, 2, 5, 6]), ref, 1),
                         dict(extra=1, length_ok=True, matches=False))
        self.assertEqual(compare(array("f", [1, 2]), ref, 1),
                         dict(extra=-1, length_ok=False, matches=False))

    def test_partial_frames(self):
        with self.assertRaises(ValueError):
            compare(array("f", [1]), bytes(8), 0)
        with self.assertRaises(ValueError):
            compare(array("f", [1, 2]), bytes(4), 0)

    @patch("linux_edit_lengths.inventory", return_value=([Path("a")], None))
    @patch("linux_edit_lengths.inspect_packets")
    def test_reject_late_cut(self, inspect, inventory):
        inspect.return_value = SimpleNamespace(frames=9001)
        with self.assertRaisesRegex(ValueError, "keyframe"):
            layout(Path("."), 300)
