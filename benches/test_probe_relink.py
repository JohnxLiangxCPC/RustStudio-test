import unittest

from probe_relink import check_gap_timing, gap_late_pairs, trace_intervals


def edge(index, dequeue, delivery, frames=480):
    # Use different hold, producer and consumer times before and after the gap.
    after = dequeue - 100
    receive = delivery - after + 4_000_000 + 250 - 300 - 400
    return (f"system gap buffer: {index} prior {frames} frames held 100 ns, "
            f"next dequeue {after} ns after return\n"
            f"system gap handoff: {index} prior producer 250 ns consumer 4000000 ns, "
            f"next held 300 ns producer 400 ns consumer {receive} ns\n")


class IntervalTests(unittest.TestCase):
    def test_rounded_threshold_and_all_classes(self):
        limit = 12_666_667  # 512 frames rounded up, plus 2 ms
        trace = "".join(edge(i, limit + a, limit + b, 512)
                        for i, (a, b) in enumerate([(1, 0), (0, 1), (1, 1), (0, 0)]))
        counts, samples = trace_intervals(trace, "system", 4)
        self.assertEqual(counts, [1, 1, 1, 1])
        self.assertEqual(samples[1], [512, limit, limit + 1])

    def test_marginals_cannot_identify_paired_delay(self):
        text = ("system gap trace: 2 intervals, 0 omitted\n"
                "system dequeue: 1 late intervals, 1 with timestamp gaps, max excess 3000 us\n"
                "system delivery: 1 late intervals, 1 with timestamp gaps, max excess 3000 us\n")
        advice = ("System audio timestamp gaps (2) with late intervals at dequeue only (0), "
                  "delivery only (0), both (1) or neither (1). Check PipeWire callback scheduling.")
        prompt, late = 12_000_000, 13_000_000
        paired = edge(0, late, late) + edge(1, prompt, prompt)
        split = edge(0, late, prompt) + edge(1, prompt, late)
        check_gap_timing(text + paired, advice, "system", "System audio", dict(jumps=2), 480)
        with self.assertRaisesRegex(ValueError, "individual gap intervals"):
            check_gap_timing(text + split, advice, "system", "System audio", dict(jumps=2), 480)

    def test_missing_invalid_and_misaligned_records(self):
        valid = edge(0, 12_000_000, 12_000_000)
        for bad in ("", valid * 2, valid.replace("handoff: 0", "handoff: 1"),
                    valid.replace("480 frames", "0 frames"), valid.replace("4000000 ns", "40000000 ns")):
            with self.assertRaises(ValueError):
                trace_intervals(bad, "system", 1)


class StallTests(unittest.TestCase):
    def test_count_only_unique_shared_frames_and_preserve_unknown(self):
        from stall_profile import local_edges
        text = ""
        for i, start in enumerate([-1, 2, 5, 9]):
            text += (f"system gap position: {i} starts {start} for 4 frames\n"
                     f"system gap cycles: {10*i} to {10*i+1}, missing 4 input frames\n"
                     f"system gap dispatch: {i} unavailable\n")
        ticks = {0: 0, 1: 2, 10: 2, 11: 2, 20: None, 21: 3}
        edges, sums = local_edges(text, "system", 4, ticks, set(range(14)))
        self.assertEqual([e["xrun_delta"] for e in edges], [2, 0, None, None])
        self.assertEqual(sums, dict(ambiguous=2, unmatched=1, unknown=7, flat=2, rise=2))
        self.assertTrue(all(e["wait_ns"] is None for e in edges))

    def test_refuse_incomplete_or_overlapping_shared_trace(self):
        from stall_profile import shared_frames
        text = ("Shared mix trace: 2 intervals, 0 omitted\nBoth inputs missing: 4 stereo frames\n"
                "Shared mix gap: 0 starts 2 for 2 frames\nShared mix gap: 1 starts 5 for 2 frames\n")
        self.assertEqual(shared_frames(text), {2, 3, 5, 6})
        for old, new in [("0 omitted", "1 omitted"), ("starts 5", "starts 3"),
                         ("4 stereo", "5 stereo"), ("gap: 1", "gap: 0")]:
            with self.assertRaises(ValueError):
                shared_frames(text.replace(old, new))

    def test_daemon_clock_break_separates_windows_without_comparing_counters(self):
        from worker_trace_pair import NODES
        from stall_profile import profile_window
        rows = []
        for i, stamp in enumerate([10, 20, 300, 300, 650, 660]):
            rows.extend([dict(type="info", count=i),
                         dict(type="clock", nsec=stamp*1000000, id=2, rate="1/48000")])
            rows.extend(dict(type="follower", name=node, id=10+j, xrun_count=i)
                        for j, node in enumerate(NODES))
        matched = {}
        report = profile_window(rows, 0, 700000000, (300000000, 400000000), matched)
        self.assertEqual(report["clock_step_ns"], 0)
        self.assertEqual(report["sequence_step"], 1)
        self.assertEqual(matched, dict(system={}, microphone={}))
        self.assertEqual([report[side]["system"] for side in ("before", "after")], [1, 1])
        for pause in (None, (450000000, 500000000)):
            with self.assertRaisesRegex(ValueError, "discontinuity"):
                profile_window(rows, 0, 700000000, pause, {})
        rows[20]["count"] = 12
        with self.assertRaisesRegex(ValueError, "discontinuity"):
            profile_window(rows, 0, 700000000, (300000000, 400000000), {})

    def test_profiler_ticks_without_full_packet_series(self):
        from worker_trace_pair import NODES, counters
        rows = []
        for i in (1, 2):
            rows.extend([dict(type="info", count=i),
                         dict(type="clock", nsec=i*10000000, id=2, rate="1/48000")])
            rows.extend(dict(type="follower", name=node, id=10+j, xrun_count=i*j)
                        for j, node in enumerate(NODES))
        ticks = {}
        summary = counters(rows, 0, 20000000, matched=ticks)
        self.assertEqual(summary["microphone"], 1)
        self.assertEqual(ticks["microphone"], {480: 1, 960: 2})
        self.assertEqual(ticks["system"], {480: 0, 960: 0})
        rows[4]["count"] = 5
        with self.assertRaisesRegex(ValueError, "discontinuity"):
            counters(rows, 0, 20000000)


class LatePairTests(unittest.TestCase):
    def setUp(self):
        self.stats = dict(jumps=2, late=[32, 64, 16], intervals_ns=[[480, 22, 27], [480, 8, 9]])
        self.text = ("system input: 5 packets, forward gaps 2\n"
                     "system gap native: 0 packet 2 driver unknown\n"
                     "system gap native: 1 packet 3 driver 1\n"
                     "system gap handoff: 0 prior producer 1 ns consumer 2 ns, "
                     "next held 3 ns producer 4 ns consumer 5 ns\n"
                     "system gap handoff: 1 prior producer 4 ns consumer 5 ns, "
                     "next held 1 ns producer 2 ns consumer 14 ns\n"
                     "system gap late: 0 packet 2 prior rejected [0, 0, 0], "
                     "next accepted [32, 64, 0], dispatch interval 24 ns\n"
                     "system gap following: 0 packet 3 accepted [0, 0, 16]\n"
                     "system gap following: 1 packet 4 rejected [0, 0, 0]\n"
                     "system gap late: 1 packet 3 prior accepted [32, 64, 0], "
                     "next accepted [0, 0, 16], dispatch interval 0 ns\n")

    def test_shared_middle_packet_and_batched_dispatch(self):
        pairs = gap_late_pairs(self.text, "system", self.stats)
        self.assertIsNone(pairs[0]["prior"])
        self.assertEqual(pairs[0]["next"], pairs[1]["prior"])
        self.assertEqual(pairs[1]["dispatch_ns"], 0)
        self.assertEqual(pairs[0]["following"], pairs[1]["next"])
        self.assertIsNone(pairs[1]["following"])

    def test_last_packet_has_no_successor(self):
        text = self.text.replace("input: 5", "input: 4")
        with self.assertRaisesRegex(ValueError, "unexpected successor"):
            gap_late_pairs(text, "system", self.stats)
        text = text.replace("packet 4 rejected [0, 0, 0]", "unavailable")
        pairs = gap_late_pairs(text, "system", self.stats)
        self.assertNotIn("following", pairs[1])

    def test_following_must_match_a_shared_packet(self):
        for old, new in [("packet 3 accepted [0, 0, 16]", "packet 3 accepted [0, 0, 15]"),
                         ("following: 0 packet 3", "following: 0 packet 4"),
                         ("packet 4 rejected [0, 0, 0]", "unavailable"),
                         ("packet 4 rejected [0, 0, 0]", "packet 4 accepted [1, 0, 0]")]:
            with self.subTest(old=old), self.assertRaises(ValueError):
                gap_late_pairs(self.text.replace(old, new), "system", self.stats)

    def test_conflicting_or_incomplete_pairs(self):
        for old, new in [("prior accepted [32", "prior accepted [33"),
                         ("rejected [0", "rejected [1"), ("[0, 0, 16]", "[0, 0, 17]"),
                         ("interval 24", "interval 23"), ("late: 1 packet 3", "late: 1 packet 2"),
                         ("input: 5", "input: 3"), ("gap native: 0", "gap native: 1"),
                         ("gap late: 1", "missing")]:
            with self.subTest(old=old), self.assertRaises(ValueError):
                gap_late_pairs(self.text.replace(old, new), "system", self.stats)
