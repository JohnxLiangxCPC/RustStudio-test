"""Controls for the startup graph-clock and retry trace comparison."""
import unittest

from pipewire_pin_retry import NODES, compare


class Startup(unittest.TestCase):
    def setUp(self):
        self.graph = {name: (i, 10 + i) for i, name in enumerate(NODES)}
        self.records = []
        for cycle in range(1, 4):
            self.records.extend([dict(type="info", count=cycle),
                                 dict(type="clock", id=7, rate="1/48000", nsec=cycle*10_000_000)])
            for i, name in enumerate(NODES):
                self.records.append(dict(type="follower", id=i, name=name,
                                         xrun_count=5 + i * (cycle - 1)))
        self.packets = [[480, 100, 480, None], [960, 633, 480, 25], [1440, 1113, 480, 0]]

    def measure(self):
        return compare(self.records, [self.packets]*2, (1440, 1440), self.graph)

    def test_only_the_gap_edge_and_its_own_follower(self):
        result = self.measure()
        self.assertEqual(result["system"]["jumps"], [[53, 0, 25]])
        self.assertEqual(result["microphone"]["jumps"], [[53, 1, 25]])
        self.assertEqual(result["microphone"]["xruns"], 2)
        self.assertEqual(result["system"]["waits"], 2)

    def test_missing_cycle_or_shared_poll_cannot_imply_zero(self):
        self.packets[0][0] = 465
        self.packets[1][3] = None
        result = self.measure()["microphone"]
        self.assertEqual(result["jumps"], [[53, None, None]])
        self.assertEqual((result["unpaired"], result["waits"], result["peak_ns"]), (1, 1, 0))

    def test_stale_identity_or_wait_rejected(self):
        self.packets[0][3] = 31
        with self.assertRaisesRegex(ValueError, "startup packets"):
            self.measure()
        self.packets[0][3] = None
        self.graph[NODES[0]] = (50, 55)
        with self.assertRaisesRegex(ValueError, "follower identity"):
            self.measure()


if __name__ == "__main__":
    unittest.main()
