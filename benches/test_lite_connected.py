import unittest

from lite_connected import mix_origin, windows
from worker_trace_pair import NODES


class ConnectedMixTests(unittest.TestCase):
    def setUp(self):
        def point(ms, wait):
            ns = ms*1_000_000
            return ns, ns+1, (0, wait, ms)

        def tick(ms, seq, system, mic):
            return dict(stamp=ms*1_000_000, sequence=seq, inputs=dict(zip(NODES, (system, mic))))

        self.samples = [point(1000, 0), point(1050, 3), point(1100, 14)]
        self.ticks = [tick(1010, 1, 0, 0), tick(1020, 2, 1, 0),
                      tick(1050, 3, 9, 3), tick(1060, 4, 10, 6), tick(1070, 5, 10, 8)]
        self.ranges = dict(system=[(0, 7), (2300, 2500)], microphone=[(2350, 2700)],
                           both=[(2350, 2500)])

    def run_windows(self, limit=4800):
        return windows(self.samples, self.ticks, 48000, limit, self.ranges)

    def test_offset_uses_raw_cycle_instead_of_delayed_input(self):
        text = ("Interrupted deliveries: 31 submitted pictures\n"
                "system last input: cycle 92000 starts 41000 for 512 frames, producer 1 ns\n"
                "Interrupted mix clock: -44000 frames from last system cycle\n")
        self.assertEqual(mix_origin(text), 48000)
        for bad in (text.split("Interrupted mix clock")[0], text+text,
                    text.replace("-44000", "-92000"), text.replace("system", "microphone")):
            with self.assertRaises(ValueError):
                mix_origin(bad)

    def test_half_open_samples_and_no_edges_across_read_boundaries(self):
        a, b = self.run_windows()["windows"]
        self.assertEqual([a["start"], b["start"]], [1, 2401])
        self.assertEqual([a["frames"], b["frames"]], [2399, 2399])
        self.assertEqual([a["wait_ns"], b["wait_ns"]], [3, 11])
        self.assertEqual([a["xruns"], b["xruns"]], [[1, 0], [0, 2]])
        self.assertEqual(a["missing"], [106, 50, 50])
        self.assertEqual(b["missing"], [99, 299, 99])

    def test_exclude_partial_window_and_absent_edges(self):
        self.ticks.pop(0)
        result = self.run_windows(4799)
        self.assertEqual(result["skipped"], 1)
        self.assertIsNone(result["windows"][0]["xruns"])
        with self.assertRaises(ValueError):
            self.run_windows(2399)

    def test_skipped_sequence_and_worker_counter_reset(self):
        self.ticks[-1]["sequence"] += 1
        self.assertIsNone(self.run_windows()["windows"][1]["xruns"])
        self.samples[-1] = (*self.samples[-1][:2], (0, 2, 1100))
        with self.assertRaises(ValueError):
            self.run_windows()
