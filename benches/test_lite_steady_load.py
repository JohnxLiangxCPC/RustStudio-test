import unittest

from lite_steady_load import overlap, partition, windows


class LoadPhases(unittest.TestCase):
    def test_whole_cycles_and_mixer_intersections(self):
        ticks = [dict(stamp=10*i, sequence=i, inputs=dict(node=i)) for i in range(18)]
        rows = [dict(ticks=(i, i+1), start=100+i, frames=2, wait_ns=wait, prior_frames=128,
                     scope="matched") for i, wait in [(0, 2666667), (4, 2666666), (7, None),
                                                      (10, 3000000), (14, 3000000)]]
        rows.append(dict(scope="outside", start=130, frames=1))
        trace = dict(complete=True, spans=[dict(start=101, frames=15), dict(start=130, frames=1)])
        result = partition(ticks, "node", dict(rows=rows, omitted=0), trace, 16, (0, 40, 90, 100, 130, 180))
        self.assertEqual(result["gaps"], dict(opening=1, sample=1, boundary=1, stop=1, tail=1, unmatched=1))
        self.assertEqual(result["long_waits"], dict(opening=1, stop=1, tail=1))
        self.assertEqual(result["unmeasured_waits"], dict(boundary=1))
        self.assertEqual(result["xruns"], dict(opening=3, sample=4, boundary=4, stop=2, tail=4))
        self.assertEqual(result["mix"], dict(opening=1, sample=2, boundary=2, stop=2, tail=2,
                                             unmatched=1, outside_gaps=6))

    def test_repeated_positions_and_missing_details(self):
        trace = dict(complete=True, spans=[dict(start=0, frames=10)])
        spans = [(-4, 6, "sample"), (4, 8, "sample")]
        self.assertEqual(overlap(trace, 10, spans, 0), dict(sample=6, multiple=2, outside_gaps=2))
        for evidence, omitted in [(trace, 1), (None, 0), (dict(complete=False), 0)]:
            self.assertEqual(overlap(evidence, 10, spans, omitted), dict(unlocated=10))
        with self.assertRaises(ValueError):
            overlap(trace, 11, spans, 0)

    def test_idle_shutdown_is_empty_and_skipped_cycles_have_no_phase(self):
        bounds = (0, 2, 8, 9, 9, 15)
        self.assertEqual(windows(bounds)["stop"], (9, 9))
        ticks = [dict(stamp=i, sequence=i, inputs=dict(node=i)) for i in (3, 5, 6)]
        stats = partition(ticks, "node", dict(rows=[], omitted=2), None, 1, bounds)
        self.assertEqual(stats["xruns"], dict(skipped=2, sample=1))
        self.assertEqual(stats["gaps"], dict(omitted=2))
        ticks[-1]["inputs"]["node"] = 4
        with self.assertRaises(ValueError):
            partition(ticks, "node", dict(rows=[], omitted=0), None, 0, bounds)
        with self.assertRaises(ValueError):
            windows((0, 2, 8, 9, 7, 15))
