"""Controls for the startup graph-clock and retry trace comparison."""
import unittest

from pipewire_pin_retry import NODES, compare, compare_mix, cut_profile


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

    def test_cut_profile_separates_xruns_gaps_and_scheduler_wait(self):
        first = (0, 1000, (100, 200, 3))
        last = (30_000_000, 30_000_100, (2100, 8200, 15))
        row = "BEFORE 480 1440 4 3 2 0 130 120 100"

        def profile(text=row, finish=last):
            return cut_profile(self.records, self.graph, first, finish, text)

        # Exclude the graph tick at 1440 and the later xrun it reports.
        self.assertEqual(profile(), "mix=960 packets=4/3 jumps=2/0 missing=130/120/100 "
                         "cycles=2 xruns=0/1 wall_us=29999 cpu_us=2 wait_us=8 slices=12")
        for invalid in (row.replace("1440", "1439"), row.replace(" 2 0 ", " 4 0 "),
                        row.replace("120 100", "80 100"), row.replace("130", "960"),
                        row + "\n" + row):
            with self.assertRaises(ValueError):
                profile(invalid)
        with self.assertRaisesRegex(ValueError, "outside"):
            profile(finish=(28_000_000, *last[1:]))
        with self.assertRaisesRegex(ValueError, "thread sample"):
            profile(finish=(*last[:2], (2100, 0, 15)))
        self.graph[NODES[1]] = (50, 55)
        with self.assertRaisesRegex(ValueError, "follower changed"):
            profile()

    def test_requested_cut_period_must_match_every_measured_cycle(self):
        def read():
            return cut_profile(self.records, self.graph, (0, 0, (0, 0, 0)),
                               (30_000_000, 30_000_100, (1000, 1000, 4)),
                               "BEFORE 480 1440 4 3 0 0 0 0 0", quantum=256)

        with self.assertRaisesRegex(ValueError, "quantum"):
            read()
        self.records[1]["duration"] = self.records[5]["duration"] = 256
        self.records[9]["duration"] = 512  # outside the half-open mix
        self.assertIn("cycles=2", read())
        self.records[5]["duration"] = 128
        with self.assertRaisesRegex(ValueError, "quantum"):
            read()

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


class Mix(unittest.TestCase):
    # System misses [400, 550), mic misses [450, 600) and starts 100 frames later.
    trace = [[[0, 0, 400, None], [1, 550, 600, 0]],
             [[0, 100, 350, None], [1, 600, 500, 0]]]

    def test_equal_totals_with_different_positions(self):
        coverage = [100, 1060, [[[420, 570]], [[450, 600]]], 120]
        self.assertEqual(compare_mix(self.trace, coverage),
                         [960, [130, 20, 20], [150, 0, 0], [100, 0, 20]])

    def test_clip_both_sides_of_mix(self):
        coverage = [100, 580, [[], [[450, 580]]], 0]
        self.assertEqual(compare_mix(self.trace, coverage),
                         [480, [0, 150, 0], [130, 0, 0], [0, 100, 0]])

    def test_reject_wrong_origin_overlaps_and_false_shared_total(self):
        for bad in [[0, 960, [[], []], 0], [100, 580, [[], []], 1],
                    [100, 580, [[[120, 160], [155, 250]], []], 0]]:
            with self.assertRaises(ValueError):
                compare_mix(self.trace, bad)


if __name__ == "__main__":
    unittest.main()
