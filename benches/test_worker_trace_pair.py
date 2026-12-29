"""Validate the paired trial without a live daemon."""
import unittest

from worker_trace_pair import NODES, counters, parse_audio


def cycle(index, runs):
    return [{"type": "info", "count": index},
            {"type": "clock", "nsec": 10*index, "id": 8, "rate": "1/48000"},
            *[{"type": "follower", "name": name, "id": i, "xrun_count": value}
              for i, (name, value) in enumerate(zip(NODES, runs))]]


class WorkerTracePair(unittest.TestCase):
    def test_delta_inside_both_reads(self):
        data = cycle(0, (0, 0)) + cycle(1, (3, 1)) + cycle(2, (3, 3)) + cycle(3, (9, 9))
        self.assertEqual(counters(data, 9, 21),
                         dict(cycles=2, span_ns=10, system=0, microphone=2))

    def test_incomplete_counts_never_become_zero(self):
        a = cycle(1, (3, 2))
        b = cycle(2, (3, 3))
        for tail in [[], b[:-1], b + b[-1:], cycle(3, (3, 3)), cycle(2, (3, 1)),
                     b[:-1] + [dict(b[-1], id=7)]]:
            with self.assertRaises((ValueError, KeyError)):
                counters(a + tail, 0, 40)

    def test_libtest_prefix_and_separate_tracks(self):
        result = parse_audio("test example ... pair polls 86 peak_other_ns 76\n"
                             "pair system 80 120000 0 0 0 80\n"
                             "pair microphone 79 119488 1 512 0 79\nok")
        self.assertEqual(result["system"]["missing"], 0)
        self.assertEqual(result["microphone"]["missing"], 512)
