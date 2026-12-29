"""Matched picture counts and CPU placement for disposable interruption trials."""
from collections import Counter
from itertools import product
import unittest

from cut_pressure import cases, check_count


class MatchedCuts(unittest.TestCase):
    def test_balanced_placement_and_queues(self):
        trials = list(cases())
        expected = product((30, 60), ("hide", "destroy"), (0, 1), (False, True), (False, True))
        self.assertCountEqual([row[:-1] for row in trials], expected)
        for i in range(0, len(trials), 4):
            quartet = trials[i:i+4]
            self.assertEqual(len({(r, p, e, cpu) for r, p, e, _, _, cpu in quartet}), 1)
            self.assertCountEqual([(q, s) for _, _, _, q, s, _ in quartet], product((0, 1), repeat=2))
        # Each (queue, placement) combination occurs twice at each position.
        for pos in range(4):
            counts = Counter((q, s) for _, _, _, q, s, _ in trials[pos::4])
            self.assertEqual(set(counts.values()), {2})
        self.assertEqual(Counter(row[-1] for row in trials), {0: 16, 1: 16})

    def test_frame_and_mix_counts_follow_the_same_cut(self):
        for fps, event, _, full, _, _ in cases():
            n = 1 if event == "hide" else 2
            tail = {30: 9600, 60: 4800}[fps]
            metrics = f"mix={n * 48000 + tail}"
            row = (f"WITHDRAW queued={12 if full else 0} before={n-int(full)} "
                   f"files={n} submitted={fps*n+6}")
            check_count(fps, event, full, row, metrics)
            for changed, mix in ((row, metrics+"0"), (row, metrics+" "+metrics),
                                 (row+"0", metrics), (row.replace("before=", "before=2"), metrics),
                                 (row.replace("files=", "partial="), metrics)):
                with self.assertRaises(ValueError):
                    check_count(fps, event, full, changed, mix)
            with self.assertRaises(ValueError):
                check_count(fps, event, not full, row, metrics)

    def test_reject_previous_longer_empty_queue_at_sixty_fps(self):
        with self.assertRaisesRegex(ValueError, "submitted"):
            check_count(60, "hide", False, "queued=0 before=1 files=1 submitted=72", "mix=57600")


if __name__ == "__main__":
    unittest.main()
