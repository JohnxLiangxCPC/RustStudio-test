"""Require strict separation from both controls and exact clock ownership."""
from copy import deepcopy
import unittest

from full_hd_empty_schedule import analyze, bounds, compare
from test_full_hd_empty_returns import fixture


def sample(lo, hi):
    def row(ns):
        return None if ns is None else dict(server=[20, ns, 2], capture=[5, 0, 1])

    return dict(inner=row(lo), outer=row(hi), pair="short_short" if hi is not None else "unknown_unknown")


def trial():
    take = fixture()
    window, = take["discontinuity"]["unaligned"]["repeat_details"]
    window.update(offset_ns=12_000_000, steps=[dict(duration=128)]*4,
                  adjacent=dict(before=dict(offset_ns=4_000_000, span_ns=8_000_000, periods=3),
                                after=dict(offset_ns=20_000_000, span_ns=8_000_000, periods=3)))
    control = sample(0, 5)
    take["paired_workers"] = dict(repeats=[dict(
        whole=sample(6, 10), initial=sample(0, 1), before=control, after=sample(1, 6),
        adjacent=dict(before=control, after=deepcopy(control)))])
    return take


class RepeatSchedule(unittest.TestCase):
    def test_separate_adjacent_and_shifted_comparisons(self):
        result = analyze(trial())
        self.assertFalse(result["continuous_clock"])
        pair, = result["pairs"]
        self.assertEqual(pair["adjacent"]["change"]["server"]["wait_ns"], "higher")
        self.assertEqual(pair["separated"]["change"]["server"]["wait_ns"], "unresolved")
        self.assertEqual(pair["separated"]["change"]["capture"]["wait_ns"], "equal")

    def test_unknown_and_one_sided_limits(self):
        center = bounds(sample(None, 3), 128)
        side = bounds(sample(5, None), 128)
        self.assertEqual(compare(center, side, side)["server"]["wait_ns"], "lower")
        self.assertEqual(compare(center, side, None)["server"]["wait_ns"], "unknown")
        self.assertEqual(compare(side, center, side)["server"]["wait_ns"], "unknown")
        with self.assertRaises(ValueError):
            bounds(sample(8, 4), 128)

    def test_reject_misaligned_or_missing_samples(self):
        for key in ("metadata", "samples", "edge", "period", "missing", "negative", "initial"):
            t = trial()
            w, = t["discontinuity"]["unaligned"]["repeat_details"]
            s, = t["paired_workers"]["repeats"]
            if key == "metadata":
                del w["adjacent"]
            elif key == "samples":
                del t["paired_workers"]["repeats"]
            elif key == "edge":
                w["adjacent"]["after"]["offset_ns"] += 1
            elif key == "period":
                w["steps"][0]["duration"] += 1
            elif key == "missing":
                w["adjacent"]["before"] = None
            elif key == "initial":
                s["initial"] = sample(11, 15)
            else:
                s["whole"]["inner"]["server"][1] = -1
            with self.subTest(key=key), self.assertRaises(ValueError):
                analyze(t)
