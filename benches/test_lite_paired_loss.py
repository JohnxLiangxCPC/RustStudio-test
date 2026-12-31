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
