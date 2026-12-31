from unittest import TestCase

from lite_paired_loss import partition
from lite_paired_schedule import Timeline


class PairedLoss(TestCase):
    def setUp(self):
        self.ticks = [dict(stamp=i*10) for i in range(7)]
        self.timeline = Timeline([(i*10, i*10, (0, 8_000_000*(i >= 3), 0),
                                   (0, 8_000_000*(i >= 5), 0)) for i in range(7)])

    def read(self, source, runs, total, period=256):
        return partition(source, runs, total, self.ticks, self.timeline, (12, 17), (10, 50), period)

    def test_unique_owners_negative_start_overlap_reordering_and_uncovered(self):
        first = dict(start=-10, frames=20, scope="matched", ticks=[1, 4], xruns=0, next_xruns=1)
        second = dict(start=12, frames=6, scope="outside")
        last = dict(start=6, frames=6, scope="matched", ticks=[4, 5], xruns=2)
        source = dict(rows=[first, second], omitted=1, tone_tail=dict(rows=[last], omitted=0))
        self.assertEqual(self.read(source, [(0, 2), (4, 20)], 18),
                         dict(load_flat_long_short=4, multiple=4, load_rise_short_long=2,
                              unobserved=6, outside=2))
        self.assertEqual(self.read(source, [(0, 6)], 6, 512), dict(load_flat_short_short=6))
        self.assertEqual(self.read(source, [], 0), {})

    def test_repeated_endpoints_across_boundary_and_uncertain_rise(self):
        clock = dict(relative_ns=[-12, 23], core_ns=[18, 23], xruns=[0, 1])
        source = dict(rows=[dict(start=0, frames=50, scope="ambiguous", driver_clock=clock)], omitted=0)
        self.assertEqual(self.read(source, [(1, 4)], 3), dict(other_possible_unknown_short=3))
        clock.update(relative_ns=[-2, 23], core_ns=[8, 23], xruns=[1, 3])
        self.assertEqual(self.read(source, [(1, 4)], 3), dict(load_rise_long_short=3))
        clock.update(xruns=[2, 1])
        with self.assertRaisesRegex(ValueError, "xrun"):
            self.read(source, [(0, 1)], 1)

    def test_two_upstream_nodes_keep_direction_and_ignore_following_cycle(self):
        from lite_paired_loss import capture_totals

        for i, tick in enumerate(self.ticks):
            tick["inputs"] = {"player": int(i >= 3), "sink": int(i >= 5)}
        edge = dict(start=0, frames=3, scope="matched", ticks=[1, 4], xruns=0)
        tail = dict(start=3, frames=2, scope="matched", ticks=[4, 5], xruns=0)
        source = dict(rows=[edge], omitted=1, tone_tail=dict(rows=[tail], omitted=0))
        paths = partition(source, [(0, 6)], 6, self.ticks, self.timeline, (12, 17), (10, 50), 256,
                          upstream=("player", "sink"))
        self.assertEqual(paths, {"load_flat_long_short:rise:flat": 3,
                                 "load_flat_short_long:flat:rise": 2, "outside": 1})
        self.assertEqual(capture_totals(paths), self.read(source, [(0, 6)], 6))
        self.assertEqual(capture_totals({"x:flat": 4, "x:rise": 5}), {"x": 9})

    def test_upstream_range_includes_all_candidates_without_picking_one(self):
        from lite_paired_loss import upstream_signals

        row = dict(scope="ambiguous", candidate_ticks=(1, 2, 3, 4))
        times = (10, 20, 30, 40)
        for values, expected in [([0, 1, 1, 1], "possible"), ([0, 0, 0, 1], "possible"),
                                 ([0, 1, 2, 4], "rise"), ([3]*4, "flat")]:
            for tick, value in zip(self.ticks[1:5], values, strict=True):
                tick["inputs"] = {"tone": value}
            self.assertEqual(upstream_signals(row, self.ticks, ["tone"], times), [expected])
        with self.assertRaisesRegex(ValueError, "endpoints"):
            upstream_signals(row, self.ticks, ["tone"], (0, 20, 30, 40))
        for value in (None, -1, 4):
            self.ticks[2]["inputs"]["tone"] = value
            with self.assertRaisesRegex(ValueError, "counter"):
                upstream_signals(row, self.ticks, ["tone"], times)

    def test_truncated_tail_does_not_imply_unique_coverage(self):
        source = dict(rows=[dict(start=0, frames=4, scope="outside")], omitted=1)
        self.assertEqual(self.read(source, [(0, 8)], 8), dict(incomplete=8))
        source.update(tone_tail=dict(rows=[], omitted=0))
        with self.assertRaisesRegex(ValueError, "tail"):
            self.read(source, [(0, 8)], 8)

    def test_missing_trace_invalid_total_and_overlap_fail(self):
        source = dict(rows=[], omitted=0)
        for runs in (None, [(0, 1)], [(0, 2), (1, 3)]):
            with self.assertRaises(ValueError):
                self.read(source, runs, 4)
