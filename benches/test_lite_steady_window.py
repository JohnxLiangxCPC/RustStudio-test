import unittest

from lite_steady import run
from lite_steady_window import partition, sample_indices


def clocks():
    return [dict(sequence=i+10, stamp=i//2, inputs=dict(node=i, upstream=i//5)) for i in range(15)]


def gap(a, wait, **kwargs):
    return dict(scope="matched", ticks=[a, a+1], wait_ns=wait, prior_frames=128, xruns=1, **kwargs)


class WideWindow(unittest.TestCase):
    def test_duplicate_stamps_and_following_observation_across_boundary(self):
        ticks = clocks()
        ticks[12]["inputs"]["node"] = 11
        flat = gap(11, 0)
        flat["xruns"] = 0
        rows = [gap(0, None), gap(1, 2666666), gap(3, 2666667), gap(8, 0), gap(9, 0), flat,
                dict(scope="outside")]
        result = partition(ticks, ticks[3:11], "node", dict(rows=rows), ["upstream"])
        self.assertEqual(result["xruns"], [3, 7, 4])
        self.assertEqual(result["upstream"]["upstream"], [0, 2, 0])
        self.assertEqual(result["gaps"], dict(before=dict(unknown_rise=1), boundary=dict(short_rise=2),
                                              sample=dict(long_rise=1, short_rise=1), after=dict(short_flat=1)))

    def test_reject_missing_counters_and_changed_samples(self):
        original = clocks()[3:11]
        for i in (0, 6, 14):
            ticks = clocks()
            del ticks[i]["inputs"]["upstream"]
            with self.assertRaises(ValueError):
                partition(ticks, original, "node", dict(rows=[]), ["upstream"])
        ticks = clocks()
        ticks[12]["inputs"]["node"] = 9
        with self.assertRaises(ValueError):
            partition(ticks, original, "node", dict(rows=[]), [])
        for sample in (ticks[:7], ticks[2:], ticks[2:4]+ticks[5:6], ticks[1:2]):
            with self.assertRaises(ValueError):
                sample_indices(ticks, sample)
        ticks[12]["sequence"] = ticks[11]["sequence"]
        with self.assertRaises(ValueError):
            sample_indices(ticks, original)

    def test_invalid_trace_settings(self):
        for args in (dict(trace=True), dict(second_period=128), dict(trace=True, second_period=128, phases=True)):
            with self.assertRaises(ValueError):
                run(None, None, 512, pressure=3, wide=True, **args)
