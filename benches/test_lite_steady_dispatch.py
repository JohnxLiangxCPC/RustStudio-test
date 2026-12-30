import unittest

from lite_steady_dispatch import dispatch_rises


def gap(wait=0, start=(-10_000_001, -10_000_000)):
    sample = None if wait is None else dict(wait_ns=wait, elapsed_ns=80)
    packet = dict(worker=sample, dispatch_ns=[list(start), [19, 20]])
    return dict(ticks=[0, 2], prior_frames=480, frames=480, packet=packet, scope="matched", xruns=3,
                signals=[dict(wake_ns=1), dict(wake_ns=1), None], bracket=["inside", "inside", "unknown"])


TICKS = [dict(stamp=10_000_000*i+11) for i in range(3)]


class SteadyDispatch(unittest.TestCase):
    def test_compare_both_uncertainty_bounds_and_deduplicate_repeated_wakes(self):
        first = gap(9_999_999, (-10_000_002, -10_000_001))
        second = gap(10_000_000, (-10_000_000, -9_999_999))
        third = gap(None)
        self.assertEqual(dispatch_rises([first, second, third], TICKS),
                         {"short_before": 1, "long_reached": 1, "unknown_uncertain": 1})
        self.assertEqual(first["dispatch"]["prior_from_first_ns"], [-2, -1])
        self.assertEqual(first["dispatch"]["wake_to_dispatch_ns"], [18, 19])
        self.assertEqual(second["dispatch"]["dispatch_span_ns"], 10_000_019)

    def test_unknown_clock_and_ambiguous_wakes_are_not_assigned(self):
        row = gap()
        row["frames"] = 960
        row["signals"][0]["wake_ns"] = -2
        self.assertEqual(dispatch_rises([row, dict(scope="outside"), dict(scope="matched", xruns=0)], TICKS),
                         {"short_unaligned": 1})
        self.assertIsNone(row["dispatch"]["wake_ns"])
        self.assertIsNone(row["dispatch"]["prior_from_first_ns"])
        row["bracket"][0] = "uncertain"
        dispatch_rises([row], TICKS)
        self.assertIsNone(row["dispatch"]["wake_to_dispatch_ns"])

    def test_reject_reversed_or_differently_bracketed_dispatches(self):
        for bounds in [(21, 22), (3, 2), (1, 3)]:
            with self.assertRaises(ValueError):
                dispatch_rises([gap(start=bounds)], TICKS)
