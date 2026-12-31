import unittest

from preview_pressure import cases, frame_deltas, settings
from worker_trace_pair import placement


class PreviewLoad(unittest.TestCase):
    def test_mirror_on_second_cpu(self):
        block = cases()
        self.assertEqual(len(block), 8)
        self.assertEqual(block[:4], block[4:][::-1])
        self.assertEqual(set(block[:4]), {(remove, nice) for remove in (False, True) for nice in (0, 10)})
        for i, (remove, nice) in enumerate(block, 1):
            config = settings(i, remove)
            self.assertEqual(config["encoder_nice"], nice)
            a, b = placement({3, 7, 12}, config["mode"], i, block_size=config["placement_block_size"])
            self.assertEqual(a, b)
            self.assertEqual(a, 3 if i <= 4 else 7)

    def test_reject_invalid_case_or_swapped_player(self):
        for i in (True, 0, -1, 9, 1.5):
            with self.assertRaises(ValueError):
                settings(i, False)
        for i, (remove, _) in enumerate(cases(), 1):
            with self.assertRaises(ValueError):
                settings(i, not remove)

    def test_progress_for_both_selections(self):
        self.assertEqual(frame_deltas([1, 10, 10, 30]), [9, 20])
        for frames in ([], [1, 2, 3], [1, 1, 2, 3], [1, 2, 3, 3], [1, 5, 3, 6], [0, 1, 3, 4]):
            with self.assertRaises(ValueError):
                frame_deltas(frames)
