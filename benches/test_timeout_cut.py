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


class DecoderMismatch(unittest.TestCase):
    def test_decode_history_reuses_one_packet_boundary_and_excludes_padding(self):
        from recording_content import LEAD_IN
        from rotation_timing import compare_history, InterruptedToneMismatch
        reference = [0.] * (7*2048)
        frames = 7*1024 - LEAD_IN - 200
        calls = []

        def decode(start, end):
            calls.append((start, end))
            data = reference[start*2048:end*2048]
            data[-1] = 1.0  # padding
            data[0] = 0.5   # presented only for the cold start
            return data

        evidence = dict(recovered=dict(delay=dict(both=0)))
        cold = InterruptedToneMismatch(dict(evidence, mismatches=[dict(start=1900)]))
        with patch("rotation_timing.timeout_tones", side_effect=[cold, evidence, evidence]):
            results = compare_history([4, 3], frames, reference, {}, "system", decode)
        self.assertEqual(calls, [(4, 7), (3, 7), (1, 7)])
        self.assertEqual([r["edge"]["first_peak"] for r in results], [.5, 0, 0])
        self.assertEqual([r["edge"]["rest_peak"] for r in results], [0, 0, 0])
        self.assertEqual([len(r["mismatches"]) for r in results], [1, 0, 0])
        with patch("rotation_timing.timeout_tones", side_effect=[evidence, evidence, cold]):
            with self.assertRaisesRegex(ValueError, "three-packet"):
                compare_history([4, 3], frames, reference, {}, "system", decode)

    def test_edits_require_a_controlled_cut_and_exact_trimmed_duration(self):
        from rotation_delay import timeout_plans
        from rotation_timing import audio_end
        from recording_content import LEAD_IN, SHORT
        with self.assertRaises(ValueError):
            list(timeout_plans(edits=True))
        cases = list(timeout_plans(interrupt=True, edits=True))
        self.assertEqual(len(cases), 4)
        self.assertTrue(all(case["timeout_edits"] and case["timeout_cut"] for case in cases))
        with self.assertRaisesRegex(ValueError, "length"):
            audio_end([0.] * (2*(LEAD_IN+SHORT+1)), SHORT, trimmed=True)

    def test_mismatch_stays_failed_with_per_channel_offsets_and_both_files(self):
        import io
        import math
        from recording_content import LEAD_IN, SHORT
        from rotation_timing import InterruptedToneMismatch, UnexpectedQueueTimeout, timeout_tones
        from timeout_profile import attach_profile

        frames = 13*SHORT
        pcm = [0.0] * (LEAD_IN * 2)
        for n in range(frames):
            system = .15 * math.sin(2*math.pi*660*n/48000)
            mic = .15 * math.sin(2*math.pi*440*n/48000) if n >= 7*SHORT else 0
            pcm.extend([mic + (0 if 2*SHORT <= n < 4*SHORT else system), mic + system])
        loss = dict(inputs=dict(microphone={}), longest=dict(start=SHORT, frames=6*SHORT, saved=6*SHORT))
        with self.assertRaises(InterruptedToneMismatch) as caught:
            timeout_tones(pcm, frames, [3, 5], loss, "microphone")
        a, b = caught.exception.evidence["mismatches"]
        self.assertEqual((a["start"], a["restart_frames"]), (960, 0))
        self.assertEqual((b["start"], b["restart_frames"]), (1440, 448))
        self.assertEqual(len(b["files"]), 2)
        self.assertEqual(b["levels"], {"system_left": 0.0})
        with self.assertRaises(InterruptedToneMismatch) as edited:
            timeout_tones(pcm, frames, [3, 5], loss, "microphone",
                          presentation=[3000, 4840], leading=[0, 2500])
        second = edited.exception.evidence["mismatches"][1]
        self.assertEqual(second["restart_frames"], 0)
        self.assertEqual(second["files"], [dict(file="00002.mp4", start=40, frames=480)])
        profiler = Mock()
        profiler.wait.return_value = 0
        prefix = dict(timeout={}, tone_failures=["independent"])
        with patch("timeout_profile.deadline_profile", return_value={"cycles": 17}), \
                self.assertRaises(UnexpectedQueueTimeout) as failure:
            attach_profile(prefix, profiler, io.StringIO("[]"), {}, 0, "", [], [])
        self.assertEqual(failure.exception.prefix["profile"], dict(cycles=17))
        self.assertEqual(failure.exception.prefix["tone_failures"], ["independent"])


    def test_nonisolated_take_still_fails_after_preserving_both_routes(self):
        import io
        from rotation_timing import UnexpectedQueueTimeout
        from timeout_profile import attach_profile

        loss = dict(inputs=dict(microphone={}, system={}, shared={}))
        prefix = dict(timeout={}, mix=dict(loss=loss, isolation_failure=dict(
            expected="microphone", observed=sorted(loss["inputs"]))))
        profiler = Mock()
        profiler.wait.return_value = 0
        profile = dict(deliveries=dict(system={}, microphone={}))
        with patch("timeout_profile.deadline_profile", return_value=profile), \
                self.assertRaises(UnexpectedQueueTimeout) as caught:
            attach_profile(prefix, profiler, io.StringIO("[]"), {}, 0, "", [], [])
        self.assertEqual(caught.exception.prefix["profile"], profile)
        self.assertNotIn("decode_history", caught.exception.prefix["mix"])


class WakeAge(unittest.TestCase):
    def cycle(self, i, signal=None, delay=0, *, sequence=None):
        stamp = 1_000_000_000 + i * 10_000_000
        followers = {}
        for k, node in enumerate(NODES):
            if not k and signal is None:
                continue
            start = stamp if k else 1_000_000_000 + signal
            wake = start + (0 if k else delay)
            followers[node] = dict(status="finished", signal=start, awake=wake, finish=wake+1)
        return dict(stamp=stamp, duration=480, sequence=i if sequence is None else sequence,
                    followers=followers, inputs={key: i for key in followers})

    def test_old_or_repeated_notification_does_not_measure_a_reconnect(self):
        from timeout_wakes import capture_wakes
        for value, kind in [(10, "repeated"), (5, "reversed"), (20, "early"), (15_000_000, "early")]:
            result = capture_wakes([self.cycle(0, 10), self.cycle(1), self.cycle(2, value, 999)])
            edge, = result["returns"]
            self.assertEqual((edge["absent"], edge["skipped"], edge["xruns"]), (1, 0, 2))
            self.assertEqual(edge["pair"]["system"]["signal"], kind)
            self.assertIsNone(edge["pair"]["system"]["wake_ns"])
            self.assertEqual(edge["pair"]["microphone"]["wake_ns"], 0)
            self.assertEqual(result["inputs"]["system"]["peak_ns"], 0)
            self.assertNotIn("1000000010", str(result))

    def test_previous_notification_needs_an_adjacent_visible_period(self):
        from timeout_wakes import capture_wakes
        for seq, kind in [(1, "previous"), (2, "early")]:
            result = capture_wakes([self.cycle(0, 10), self.cycle(1, 11, 6, sequence=seq)])
            self.assertEqual(result["inputs"]["system"]["signals"], {"current": 1, kind: 1})
            self.assertEqual(result["inputs"]["system"]["measured"], 2 if seq == 1 else 1)
            self.assertFalse(result["returns"])

    def test_staggered_start_and_bounded_return_samples(self):
        from timeout_wakes import capture_wakes
        rows = [self.cycle(i, i*10_000_000 if i%2 else None) for i in range(37)]
        report = capture_wakes(rows)
        self.assertEqual((len(report["returns"]), report["omitted"]), (16, 1))
        self.assertEqual(report["returns"][0]["cycle"], 3)
        self.assertEqual(report["inputs"]["system"]["measured"], 18)


class DeliveryTest(unittest.TestCase):
    report = """Interrupted deliveries: 74 submitted pictures
system gap trace: 1 intervals, 0 omitted
system gap cycles: 47040 to 48000, missing 480 input frames
system gap position: 0 starts 125 for 480 frames
system gap buffer: 0 prior 480 frames held 8 ns, next dequeue 101 ns after return
system gap native: 0 packet 7 driver 960, available 2 to 1, discontinuity false to true, reasons none to empty_sized+pause, empty 1 chunks 360 frames at 240
system gap handoff: 0 prior producer 1 ns consumer 11 ns, next held 4 ns producer 6 ns consumer 7 ns
system gap poll: 0 0 intervening, before final poll 20 ns, until dequeue 80 ns, first callback 50 ns, callback relative to cycle 70 to 71 ns, input after first 20 ns
"""

    def setUp(self):
        self.cycles = [dict(stamp=ms*1_000_000, sequence=i, inputs={} if i==1 else {NODES[0]: i},
                            duration=480) for i, ms in enumerate((980, 990, 1000))]

    def trace(self, edge):
        from timeout_cut import cut_delivery

        def point(offset):
            return 10**9 + offset, 10**9 + offset + 1, ()
        pairs = [(point(offset), point(offset+2)) for offset in (-150, -50, 60, edge)]
        loss = dict(inputs=dict(system={}), longest=dict(start=100, frames=500))
        records = []
        for cycle in self.cycles:
            records.append(dict(type="clock", nsec=cycle["stamp"]))
            for node, count in cycle["inputs"].items():
                records.append(dict(type="follower", name=node, xrun_count=count, status="not-triggered"))
        item, = cut_delivery(self.report, pairs, [point(-500), point(500)], self.cycles, 47000,
                             loss, records)["gaps"]
        return item

    def test_capture_and_delivery_can_land_on_opposite_sides_of_restore(self):
        item = self.trace(100)
        self.assertEqual((item["callback"], item["delivery"]), ("restore", "after"))
        self.assertEqual((item["route"]["absent_frames"], item["route"]["xruns"]), (480, 2))
        self.assertEqual((item["overlap"], item["return_minus_mix_end"]), (475, 5))
        self.assertEqual(item["route"]["return_cycle"], 1000)
        self.assertIsNone(self.trace(90)["callback"])

    def test_visible_follower_is_separate_from_an_empty_buffer_declaration(self):
        self.assertEqual(self.trace(100)["coverage"],
                         dict(absent=240, absent_empty=240, visible=0, visible_empty=0))
        self.cycles[1]["inputs"][NODES[0]] = 1
        item = self.trace(100)
        self.assertEqual(item["followers"][1], [480, "not_triggered", None])
        self.assertEqual(item["coverage"], dict(absent=0, absent_empty=0, visible=240, visible_empty=240))
        self.assertEqual(item["native"]["empty"]["overlap"], 240)
        self.report = self.report.replace("driver 960", "driver unknown")
        self.assertIsNone(self.trace(100)["coverage"])
        self.assertIsNone(self.trace(100)["visible_periods"])

    def test_inconsistent_native_index_and_packet_size_are_rejected(self):
        original = self.report
        for a, b in (("native: 0", "native: 1"), ("prior 480 frames", "prior 0 frames")):
            self.report = original.replace(a, b)
            with self.assertRaisesRegex(ValueError, "cut packet order"):
                self.trace(100)

    def test_missing_counter_and_profiler_skip_are_different(self):
        self.cycles[0]["inputs"] = {}
        self.assertIsNone(self.trace(100)["route"]["xruns"])
        self.cycles[2]["sequence"] += 1
        with self.assertRaisesRegex(ValueError, "missing profiler record"):
            self.trace(100)
