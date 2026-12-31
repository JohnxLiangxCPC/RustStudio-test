"""A preceding packet has its own schedule, distinct from the missing packet and its return."""
import unittest

from full_hd_preceding import preceding_packets, preceding_edges
from test_worker_trace_pair import cycle


class Preceding(unittest.TestCase):
    def setUp(self):
        self.records = []
        for i in range(1, 8):
            block = cycle(i, (0, 0))
            stamp = i*10**7
            block[1].update(duration=480, nsec=stamp, position=i*480)
            for follower in block[2:]:
                follower.update(status="finished", signal=stamp+100, awake=stamp+120, finish=stamp+180)
            self.records.extend(block)
        self.text = (
            "system gap trace: 1 intervals, 0 omitted\n"
            "system gap cycles: 1440 to 2400, missing 480 input frames\n"
            "system gap predecessor: 0 after 480 frames offset 0, cycle 480, dequeue 10003000 ns, "
            "runnable wait 0 ns, delivery 10004000 ns, driver 480\n"
            "system input return: 0 dequeue 1000 to 1010 ns, delivery 1060 to 1070 ns from cycle\n"
            "system gap buffer: 0 prior 480 frames held 100 ns, next dequeue 19999900 ns after return\n"
            "system gap handoff: 0 prior producer 10 ns consumer 8 ns, next held 10 ns producer 20 ns consumer 30 ns\n"
            "system gap dispatch: 0 unavailable\n"
            "microphone gap trace: 0 intervals, 0 omitted\n")
        self.tracks = dict(system=dict(gaps=[dict(prior_frames=480, frames=480, driver_step=960,
                                                   dispatch=dict(waited_period=True))], losses=[]),
                           microphone=dict(gaps=[], losses=[]))

    def edge(self):
        return preceding_packets(self.records, 0, 80*10**6, self.text, self.tracks)["system"][0]

    def test_wait_comparison_uses_only_equal_contiguous_preceding_packets(self):
        self.tracks["system"]["losses"] = [dict(frames=480)]
        with self.assertRaisesRegex(ValueError, "paired capture waits"):
            self.edge()
        self.text += ("System audio paired capture waits at 1 of 1 raw timestamp gaps. "
                      "Runnable wait reached one packet period before the gap only at 0, "
                      "on return only at 1, in both intervals at 0, in neither at 0.\n")
        self.edge()
        self.text = self.text.replace("driver 480", "driver unknown")
        with self.assertRaisesRegex(ValueError, "paired capture waits"):
            self.edge()

    def test_prior_packet_uses_its_actual_driver_tick(self):
        edge = self.edge()
        self.assertEqual(edge["wait_ns"], 0)
        self.assertEqual(edge["delivery_ns"], 10_004_000)
        timing = edge["timing"]
        self.assertEqual(timing["dequeue_ns"], [1000, 1010])
        self.assertEqual(timing["dequeue_minus_awake_ns"], [880, 890])
        self.assertEqual(timing["read_ns"], [1100, 1120])

    def test_ambiguous_stale_or_late_notifications_do_not_assign_wakes(self):
        row = self.records[14]
        row.update(signal=30_000_200, awake=30_000_250)
        self.assertIsNone(self.edge()["timing"]["notification"])
        row.update(signal=40_000_100)
        self.records[10].update(awake=30_000_080)
        self.assertNotIn("dequeue_minus_awake_ns", self.edge()["timing"])
        self.records[10].update(signal=20_000_100)
        self.assertIsNone(self.edge()["timing"]["notification"])

    def test_unknown_wait_noncontiguous_edges_and_clock_collision(self):
        self.text = self.text.replace("wait 0 ns", "wait unavailable")
        self.assertIsNone(self.edge()["wait_ns"])
        self.text = self.text.replace("offset 0", "offset 1")
        self.assertNotIn("timing", self.edge())
        self.text = self.text.replace("offset 1", "offset 0")
        self.records[13]["nsec"] = 30_000_001
        self.assertNotIn("timing", self.edge())
        self.assertEqual(list(preceding_edges("system gap predecessor: 0 none", "system", 1)), [None])
        for bad in ("", self.text+self.text, self.text.replace("after 480", "after 0")):
            with self.assertRaises(ValueError):
                list(preceding_edges(bad, "system", 1))
