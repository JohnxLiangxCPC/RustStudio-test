import unittest
from unittest.mock import Mock, patch

from timeout_cut import NODES, interrupt, profile_cut


class CutProfile(unittest.TestCase):
    def setUp(self):
        def point(ms, n):
            return ms*1_000_000, (ms+1)*1_000_000, (n, 2*n, 3*n)
        self.pairs = [(point(ms, i), point(ms+2, 10*i)) for i, ms in enumerate((100, 110, 175, 185))]
        self.ticks = [dict(stamp=ms*1_000_000, sequence=i, driver_xruns=i,
                           inputs={node: i for node in NODES if node == NODES[0] or i != 2})
                      for i, ms in enumerate((110, 113, 125, 140, 174, 175))]
        self.gap = dict(start=6*48, frames=75*48)

    def read(self, retry=300):
        return profile_cut(self.pairs, self.ticks, 4800, self.gap, retry*1_000_000)

    def test_common_interior_and_incomplete_edges(self):
        row = self.read()
        phases = row["phases"]
        self.assertEqual([v["longest_overlap"] for v in phases.values()], [4*48, 62*48, 3*48])
        self.assertEqual(row["outside_or_unread"], 6*48)
        hold = phases["hold"]
        self.assertEqual(hold["cycles"], 4)
        self.assertEqual(hold["capture"]["runnable_wait_ns"], 2)
        self.assertEqual(hold["service"]["runnable_wait_ns"], 20)
        self.assertEqual(hold["service"]["after_ns"], 2_000_000)
        self.assertEqual(hold["capture"]["before_ns"], 2_000_000)
        self.assertEqual(hold["microphone"], dict(absent=1, edges=1, xruns=1))
        self.assertEqual(hold["system"]["xruns"], 3)
        self.assertIsNone(phases["disconnect"]["driver"]["xruns"])

    def test_retry_overlap_reversed_reads_and_incomplete_cycles(self):
        with self.assertRaisesRegex(ValueError, "isolated"):
            self.read(188)
        self.ticks[2]["sequence"] += 1
        with self.assertRaisesRegex(ValueError, "incomplete"):
            self.read()
        self.pairs[1] = self.pairs[1][::-1]
        with self.assertRaisesRegex(ValueError, "overlapping"):
            self.read()

    def test_reconnect_when_the_first_detached_sample_fails(self):
        link = Mock()
        with patch("worker_trace_pair.sample", side_effect=[1, 2, OSError()]), self.assertRaises(OSError):
            interrupt(None, None, link, ("source", "sink"))
        self.assertEqual([c.args for c in link.call_args_list], [("source", "sink", "-d"), ("source", "sink")])
