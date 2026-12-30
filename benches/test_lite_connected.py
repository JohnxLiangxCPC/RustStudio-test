import unittest

from lite_connected import check_edges, connected_spans, mix_origin, windows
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

    def test_spans_keep_the_true_start_even_before_the_first_sample(self):
        self.ranges["system"] = [(0, 3), (3, 7), (2300, 2400), (2400, 2500), (4700, 5000)]
        spans = self.run_windows()["loss_spans"]
        self.assertEqual(spans["system"], [[0, 7], [2300, 2500], [4700, 4800]])
        self.assertEqual(spans["microphone"], [[2350, 2700]])
        self.assertEqual(self.ranges["system"][-1], (4700, 5000))

    def test_loss_entirely_in_a_read_or_starting_at_the_cut(self):
        self.ranges = dict(system=[(2400, 2401)], microphone=[(4800, 4900)], both=[])
        data = self.run_windows()
        self.assertEqual(data["loss_spans"], dict(system=[[2400, 2401]], microphone=[]))
        self.assertTrue(all(not any(w["missing"]) for w in data["windows"]))
        self.assertEqual(data["events"][2]["missing"], [1, 0, 0])

    def test_invalid_traces_are_not_silently_reordered(self):
        for span in [(-1, 4), (2, 2), (5, 8)]:
            with self.subTest(span=span), self.assertRaises(ValueError):
                connected_spans(dict(system=[(0, 6), span], microphone=[]), 20)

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

    def test_clock_during_read_has_two_distinct_boundary_edges(self):
        data = self.run_windows()
        self.assertEqual(data["groups"]["within"], dict(edges=2, xruns=[1, 2]))
        self.assertEqual(data["groups"]["boundary"], dict(edges=2, xruns=[9, 6]))
        self.assertEqual([w["boundary_overlap"] for w in data["windows"]],
                         [[100, 50, 50], [99, 299, 99]])
        events = [e for e in data["events"] if e["kind"] == "boundary"]
        self.assertEqual([e["missing"] for e in events], [[100, 50, 50], [100, 300, 100]])
        self.assertEqual([e["start"] for e in events], [960, 2400])
        # Frame 2400 belongs to the second edge but neither scheduler window.
        self.assertEqual(events[0]["start"]+events[0]["frames"], events[1]["start"])

    def test_single_crossing_and_independent_counters(self):
        self.ticks.pop(2)
        for tick in self.ticks[2:]:
            tick["sequence"] -= 1
            tick["inputs"][NODES[0]] = 1
        data = self.run_windows()
        self.assertEqual(data["groups"]["boundary"], dict(edges=1, xruns=[0, 6]))
        self.assertEqual([w["boundary_overlap"] for w in data["windows"]],
                         [[0, 50, 0], [0, 299, 0]])
        self.assertEqual(data["windows"][0]["xruns"], [1, 0])
        self.assertEqual(data["windows"][1]["xruns"], [0, 2])
        self.assertEqual(data["events"][1]["missing"], [200, 350, 150])

    def test_do_not_bridge_a_profiler_break_or_a_dropped_window(self):
        self.ticks.pop(2)
        data = self.run_windows(4799)
        self.assertEqual(data["breaks"], 1)
        self.assertEqual(data["groups"]["excluded"], dict(edges=1, xruns=[0, 2]))
        self.assertEqual(data["groups"]["boundary"], dict(edges=0, xruns=[0, 0]))
        self.assertEqual(data["windows"][0]["boundary_overlap"], [0, 0, 0])
        self.assertEqual([e["edge"] for e in data["events"]], [0])

    def test_reject_resets_between_samples_and_inconsistent_phase_totals(self):
        schedule = {name: dict(phases=dict(connected=dict(edges=4, xruns=count)))
                    for name, count in zip(("system", "microphone"), (10, 8))}
        data = self.run_windows()
        check_edges(data, schedule)
        schedule["system"]["phases"]["connected"]["xruns"] -= 1
        with self.assertRaises(ValueError):
            check_edges(data, schedule)
        self.ticks[2]["sequence"] = 2
        with self.assertRaises(ValueError):
            self.run_windows()
        self.ticks[2]["sequence"] = 3
        self.ticks[2]["inputs"][NODES[0]] = 0
        with self.assertRaises(ValueError):
            self.run_windows()
