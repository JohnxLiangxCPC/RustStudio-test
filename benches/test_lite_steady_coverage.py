import unittest

from lite_steady_coverage import loss_coverage


def gap(start, width, *, status="none", scope="matched", rise=1, wait=10_000_000):
    return dict(start=start, frames=width, scope=scope, xruns=rise, prior_frames=480, wait_ns=wait,
                empty=dict(status=status, offset=-4, frames=12))


def loss(*spans):
    return dict(complete=True, spans=[dict(start=a, frames=n) for a, n in spans])


class SteadyCoverage(unittest.TestCase):
    def test_clip_empty_to_gap_and_partition_repeated_positions_once(self):
        rows = [gap(10, 12, rise=0), gap(-2, 20, status="positioned")]
        self.assertEqual(loss_coverage(rows, 0, loss((0, 22)), 22),
                         dict(empty_rise=6, plain_rise=4, multiple=8, plain_flat=4, long_wait=14))

    def test_only_known_waits_count_and_unobserved_is_not_a_zero_counter(self):
        rows = [gap(4, 5, status="clock", wait=None), gap(9, 3, scope="outside"),
                gap(14, 7, rise=0, wait=9_999_999)]
        self.assertEqual(loss_coverage(rows, 1, loss((2, 9), (11, 6)), 15),
                         dict(unresolved=4, unlocated_rise=5, plain_unmatched=3, plain_flat=3))
        self.assertEqual(loss_coverage([], 0, loss((7, 4)), 4), dict(outside=4))

    def test_incomplete_evidence_and_invalid_totals(self):
        self.assertIsNone(loss_coverage([], 0, None, 3))
        self.assertIsNone(loss_coverage([], 1, dict(complete=False), 3))
        self.assertEqual(loss_coverage([], 0, loss(), 0), {})
        with self.assertRaises(ValueError):
            loss_coverage([], 0, loss((1, 2)), 3)
        with self.assertRaises(ValueError):
            loss_coverage([], 0, loss((0, 3), (2, 1)), 4)
