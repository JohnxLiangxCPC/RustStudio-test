import unittest

from probe_relink import check_shared_spans, check_gap_timing, trace_intervals


def edge(index, dequeue, delivery, frames=480):
    # Use different hold, producer and consumer times before and after the gap.
    after = dequeue - 100
    receive = delivery - after + 4_000_000 + 250 - 300 - 400
    return (f"system gap buffer: {index} prior {frames} frames held 100 ns, "
            f"next dequeue {after} ns after return\n"
            f"system gap handoff: {index} prior producer 250 ns consumer 4000000 ns, "
            f"next held 300 ns producer 400 ns consumer {receive} ns\n")


class RelinkProfileTests(unittest.TestCase):
    def setUp(self):
        self.output = """system gap position: 0 starts 700 for 480 frames
system gap cycles: 480 to 1440, missing 480 input frames
system gap native: 0 packet 2 driver 960, available 0 to 0, discontinuity false to false, reasons none to none, empty none
system gap dispatch: 0 elapsed 900 ns, CPU 40 ns, runnable wait 0 ns, timeslices 2
system gap position: 1 starts 3000 for 480 frames
system gap cycles: 1920 to 2880, missing 480 input frames
system gap native: 1 packet 5 driver 960, available 0 to 0, discontinuity false to true, reasons none to empty_sized, empty 1 chunks 480 frames at 0
system gap dispatch: 1 unavailable"""
        self.cycles = [dict(stamp=n*10_000_000, duration=480,
                            inputs={} if n == 2 else {"ruststudio-system": int(n >= 3)})
                       for n in range(1, 7)]

    def edges(self):
        from probe_relink import relink_edges
        track = dict(jumps=2, intervals_ns=[[480, 900, 900], [480, 800, 800]])
        return relink_edges(self.output, "system", track, self.cycles, set(range(3000, 3200)))

    def test_separate_xruns_absence_and_empty_declarations(self):
        a, b = self.edges()
        self.assertEqual((a["xrun_delta"], a["absent"], a["wait_ns"], a["shared"]), (1, 480, 0, 0))
        self.assertEqual((b["xrun_delta"], b["absent"], b["wait_ns"], b["shared"]), (0, 0, None, 200))
        self.assertEqual((b["visible"], b["empty"]["overlap"]), (1, 480))

    def test_absent_endpoint_is_unknown(self):
        self.cycles[0]["inputs"] = {}
        self.assertIsNone(self.edges()[0]["xrun_delta"])

    def test_missing_cycle_or_duplicate_clock_is_not_an_absent_follower(self):
        self.cycles.append(self.cycles[-1])
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.edges()
        self.cycles.pop()
        del self.cycles[1]
        with self.assertRaisesRegex(ValueError, "incomplete"):
            self.edges()


class MixBoundsTests(unittest.TestCase):
    def test_pre_roll_changes_jump_count_but_not_missing_frames(self):
        from probe_relink import repeated_spans
        text = ("system gap position: 0 starts -768 for 256 frames\n"
                "system gap position: 1 starts 31744 for 24832 frames\n"
                "system gap position: 2 starts 144000 for 512 frames")
        row = dict(system=dict(jumps=3, widest=24832))
        params = (("1", "24832"), ("31744", "31744"))
        tail = repeated_spans(text, row, "system", 24832, *params)
        self.assertEqual(tail, (24832, 87424))
        self.assertEqual(row["system"]["spans"], [[31744, 56576]])
        self.assertEqual(row["system"]["outside"], [[-768, -512], [144000, 144512]])
        with self.assertRaisesRegex(ValueError, "length"):
            repeated_spans(text, row, "system", 25088, *params)
        with self.assertRaisesRegex(ValueError, "length"):
            repeated_spans(text.replace("-768", "-128"), row, "system", 24832, *params)


class SharedTraceTests(unittest.TestCase):
    def setUp(self):
        self.row = dict(first="system", shape="split", affected=[27000, 18000, 0, 9000],
                        system=dict(spans=[[6000, 33000]]), microphone=dict(spans=[[9000, 12000], [18000, 24000]]))
        self.output = ("Shared mix trace: 2 intervals, 0 omitted\n"
                       "Shared mix gap: 0 starts 9000 for 3000 frames\n"
                       "Shared mix gap: 1 starts 18000 for 6000 frames\n"
                       "Longest shared gap: 6000 stereo frames from 18000 at 48000 Hz\n"
                       "Longest gap on one or both inputs: 27000 stereo frames from 6000 at 48000 Hz")

    def test_both_overlaps_contribute(self):
        check_shared_spans(self.output, self.row)
        self.assertEqual(self.row["shared"], [(9000, 12000), (18000, 24000)])

    def test_reject_incomplete_or_shifted_trace(self):
        for old, new in (("0 omitted", "1 omitted"), ("starts 9000", "starts 9300"), ("from 18000", "from 9000")):
            with self.subTest(old=old), self.assertRaises(ValueError):
                check_shared_spans(self.output.replace(old, new), self.row)

    def test_reject_only_last_overlap(self):
        self.row["affected"] = [30000, 21000, 3000, 6000]
        with self.assertRaisesRegex(ValueError, "shared gaps"):
            check_shared_spans(self.output, self.row)

    def test_short_additional_gap_still_counts(self):
        self.row["microphone"]["spans"].append([26000, 26256])
        self.row["affected"] = [27000, 17744, 0, 9256]
        extra = "Shared mix gap: 2 starts 26000 for 256 frames"
        output = self.output.replace("2 intervals", "3 intervals")
        check_shared_spans(output + "\n" + extra, self.row)
        with self.assertRaisesRegex(ValueError, "shared trace"):
            check_shared_spans(output, self.row)

    def test_short_jumps_cannot_replace_planned_cut(self):
        self.row["microphone"]["spans"][0][1] = 9256
        self.row["affected"] = [27000, 20744, 0, 6256]
        with self.assertRaisesRegex(ValueError, "inside"):
            check_shared_spans(self.output, self.row)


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
