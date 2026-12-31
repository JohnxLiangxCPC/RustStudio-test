import unittest

from dual_driver_load import cases, counters, phases, RATE, NS


class DualDriverLoad(unittest.TestCase):
    def test_compare_placement_in_both_orders(self):
        trials = list(cases())
        self.assertEqual(len(trials), 8)
        self.assertEqual({(r["cut"], r["slot"], r["shared_cpu"]) for r in trials},
                         {(k, i, shared) for k in ("system", "microphone")
                          for i in (0, 1) for shared in (True, False)})
        for left, right in zip(trials[:4], reversed(trials[4:])):
            self.assertEqual(dict(left, slot=1), right)
            self.assertEqual(left["separate"], left["cut"])

    def test_continuous_controls_only_differ_by_link_change_and_reverse_order(self):
        values = list(cases(controls=True))
        self.assertEqual(len(values), 16)
        for a, b in zip(values[::2], values[1::2], strict=True):
            control, cut = (b, a) if a["slot"] else (a, b)
            self.assertIn(cut["cut"], ("system", "microphone"))
            self.assertEqual(control, dict(cut, cut=None))

    def test_controlled_change_is_strictly_inside_reserved_second(self):
        self.assertEqual(phases(RATE, (4*NS, 4*NS+1, 4*NS+2, 5*NS-1)), [3*RATE]*3+[4*RATE-1])
        for edges in ((4*NS-1, 4*NS, 4*NS+1, 4*NS+2), (4*NS, 4*NS, 4*NS+1, 5*NS), (4*NS,)*4):
            with self.assertRaises(ValueError):
                phases(RATE, edges)

    def test_separate_follower_deltas_with_repeated_driver_time(self):
        rows = [dict(sequence=n, stamp=t, inputs=dict(capture=c, source=s))
                for n, t, c, s in [(11, 0, 2, 3), (12, 0, 2, 4), (14, 500, 3, 8)]]
        self.assertEqual(counters(rows, ("capture", "source")),
                         dict(xruns=[1, 5], cycles=3, skipped=1, span_ns=500))
        for bad in (dict(sequence=12), dict(inputs=dict(capture=3)),
                    dict(inputs=dict(capture=3, source=3))):
            with self.assertRaises(ValueError):
                counters([*rows[:2], dict(rows[2], **bad)], ("capture", "source"))
