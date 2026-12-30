import unittest

from lite_steady_phases import classify, partition
from worker_trace_pair import NODES


def tick(stamp, seq, a, b):
    return dict(stamp=stamp, sequence=seq, inputs=dict(zip(NODES, (a, b), strict=True)))


POINTS = [(n, n+2, (n, n*2, n)) for n in range(0, 700, 100)]


class CapturePhases(unittest.TestCase):
    def test_reads_and_spanning_intervals_have_no_owner(self):
        bounds = {"sample": (202, 300), "shutdown": (302, 400)}
        self.assertEqual(classify(bounds, 202, 299), "sample")
        for a, b in ((202, 300), (300, 301), (301, 302), (299, 310)):
            self.assertEqual(classify(bounds, a, b), "boundary")
        with self.assertRaises(ValueError):
            classify(bounds, 301, 299)

    def test_scheduled_ticks_and_dispatch_bounds_are_distinct(self):
        ticks = [tick(250, 1, 1, 0), tick(270, 2, 1, 2), tick(440, 3, 2, 2),
                 tick(470, 4, 4, 3), tick(530, 7, 4, 5), tick(550, 8, 4, 6)]
        rows = [dict(scope="matched", frames=512, ticks=[2, 3],
                     packet=dict(dispatch_ns=[[34, 37], [68, 70]])),
                dict(scope="matched", frames=256, ticks=[1, 2],
                     packet=dict(dispatch_ns=[[-142, -141], [0, 1]])),
                dict(scope="ambiguous", frames=256)]
        data = partition(ticks, POINTS, dict(system=dict(rows=rows, omitted=1)))
        self.assertEqual(data["xruns"], dict(sample=[0, 2], boundary=[1, 0], shutdown=[2, 1],
                                             skipped=[0, 2], tail=[0, 1]))
        self.assertEqual(data["worker"]["tail"], dict(elapsed_ns=98, wait_ns=200))
        self.assertEqual(data["gaps"]["system"], dict(
            scheduled=dict(shutdown=[1, 512], boundary=[1, 256], ambiguous=[1, 256]),
            dispatch=dict(tail=1, boundary=1), omitted=1))

    def test_reject_bad_phases_and_resets(self):
        a = tick(80, 1, 2, 2)
        for b in (tick(70, 2, 3, 3), tick(90, 1, 3, 3), tick(90, 2, 1, 2)):
            with self.assertRaises(ValueError):
                partition([a, b], POINTS, {})
        with self.assertRaises(ValueError):
            partition([a], POINTS[:-1], {})
