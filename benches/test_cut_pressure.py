"""Matched picture counts and CPU placement for disposable interruption trials."""
from collections import Counter
from io import StringIO
from itertools import product
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from cut_pressure import Load, blocks, cases, check_count, first_jumps, matched_block
from worker_trace_pair import ProfileBreak


class MatchedCuts(unittest.TestCase):
    def test_only_a_complete_fresh_quartet_survives_a_profile_break(self):
        block = list(cases())[:4]
        calls = []
        log = StringIO()

        def run(case):
            calls.append(case)
            if len(calls) == 3:
                raise ProfileBreak(1_000_000, 990_000, 2)
            return f"MATCH {len(calls)}"

        self.assertEqual(matched_block(block, run, 1, log), [f"MATCH {i}" for i in range(4, 8)])
        self.assertEqual(calls, block[:3]+block)
        self.assertIn("discarded=2 delta_ns=-10000 step=2", log.getvalue())
        self.assertIn("DISCARD MATCH 1", log.getvalue())
        self.assertNotIn("1000000", log.getvalue())

    def test_exhaustion_and_non_clock_failures_still_fail(self):
        block = list(cases())[:4]
        for failure, attempts in ((ProfileBreak(22, 22, 1), 3), (ValueError("MP4"), 1)):
            calls = []

            def run(case):
                calls.append(case)
                raise failure

            with self.assertRaises(type(failure)):
                matched_block(block, run, 2, StringIO())
            self.assertEqual(calls, [block[0]]*attempts)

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

    def test_unpinned_load_and_queue_pairs_use_both_periods(self):
        plan = list(blocks(None, True))
        self.assertEqual([q for q, _ in plan], [128, 256, 256, 128]*4)
        for q in (128, 256):
            self.assertEqual([case for period, group in plan if period == q for case in group],
                             list(cases()))
        self.assertEqual([q for q, _ in blocks(512, False)], [512]*8)

    @patch("cut_pressure.os.sched_setaffinity")
    @patch("cut_pressure.os.sched_getaffinity", return_value={1, 3})
    @patch("cut_pressure.sp.Popen")
    def test_baseline_preserves_mask_without_starting_encoder(self, popen, affinity, pin):
        worker = Path("/proc/12/task/13")
        cli = Mock(pid=12)
        cli.poll.return_value = None
        baseline = Load(None, 0, False, 128, unpinned=True)
        with patch.object(Path, "read_bytes", return_value=b"pipewire-audio"):
            baseline.begin(cli, worker)
        baseline.end(cli, worker)
        self.assertEqual(baseline.summary, "allowed=2 encoded=0 load_us=0")
        affinity.side_effect = lambda task: {3} if task == 13 else {1, 3}
        with self.assertRaisesRegex(ValueError, "placement changed"):
            baseline.end(cli, worker)
        pin.assert_not_called()
        popen.assert_not_called()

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

    def test_jump_crosses_origin_published_end_or_mix_end(self):
        totals = "mix=52800 jumps=2/1"
        self.assertEqual(first_jumps(["JUMP 1 46380 46500", "JUMP 0 -100 20"], totals, "hide"),
                         "100/20/0/0/0/20/100/0")
        self.assertEqual(first_jumps(["JUMP 0 52700 53000"], "mix=52800 jumps=1/0", "hide"),
                         "0/0/100/200/0/0/0/0")
        self.assertEqual(first_jumps(["JUMP 1 94400 94500"], "mix=100800 jumps=0/1", "destroy"),
                         "0/0/0/0/0/0/100/0")
        for bad in ([], ["JUMP 1 0 150"], ["JUMP 0 4 100"], ["JUMP 0 0 100"]*2):
            with self.assertRaises(ValueError):
                first_jumps(bad, "mix=52800 jumps=1/0", "hide")

    def test_reject_previous_longer_empty_queue_at_sixty_fps(self):
        with self.assertRaisesRegex(ValueError, "submitted"):
            check_count(60, "hide", False, "queued=0 before=1 files=1 submitted=72", "mix=57600")


if __name__ == "__main__":
    unittest.main()
