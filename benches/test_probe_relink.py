import unittest

from probe_relink import return_read, return_span, check_shared_spans, check_gap_timing, trace_intervals


def edge(index, dequeue, delivery, frames=480):
    # Use different hold, producer and consumer times before and after the gap.
    after = dequeue - 100
    receive = delivery - after + 4_000_000 + 250 - 300 - 400
    return (f"system gap buffer: {index} prior {frames} frames held 100 ns, "
            f"next dequeue {after} ns after return\n"
            f"system gap handoff: {index} prior producer 250 ns consumer 4000000 ns, "
            f"next held 300 ns producer 400 ns consumer {receive} ns\n")


class PlaybackHintTests(unittest.TestCase):
    def test_request_does_not_follow_the_next_offer_or_the_other_input(self):
        from probe_relink import playback_hint
        message = ("Microphone: longest packet was 512 frames with a 960-frame request "
                   "(10.67 ms vs 20.00 ms requested). Keep your source playing. "
                   "Pause other low-latency playback or increase the player's buffer if available. "
                   "A larger buffer may add delay.")
        affected = dict(holes=128, jumps=1)
        sizes = ("128", "512")
        self.assertEqual(playback_hint("", message, "Microphone", 960, sizes, affected),
                         dict(request=960, maximum=512, shown=True))
        for bad in ("", message+"\n"+message, message.replace("960", "1024"),
                    message.replace("10.67", "20.00"), message.replace("other ", ""),
                    message.replace("512", "128"), message.replace("Microphone", "System audio")):
            with self.assertRaises(ValueError):
                playback_hint("", bad, "Microphone", 960, sizes, affected)
        with self.assertRaises(ValueError):
            playback_hint(message, message, "Microphone", 960, sizes, affected)
        for track, high in [(dict(affected, holes=0), 512), (dict(affected, jumps=0), 512),
                            (affected, 960), (affected, 1024)]:
            self.assertFalse(playback_hint("", message, "System audio", 960, (128, high), track)["shown"])


class ReadRefreshTests(unittest.TestCase):
    def setUp(self):
        self.track = dict(expired=0, holes=224, underrun=32)
        self.output = ("system: 143744/144000 aligned frames, missing 256, peak 0, "
                       "discontinuities 0, resyncs 1, rejected 0\n"
                       "system clock resets: 0 marked, 1 forward, 0 overlap, 0 phase\n"
                       "system pre-mix refresh: 2 attempts, 1 extensions, 256 of 512 pending frames covered\n"
                       "system forward restart: 1 extensions, 256 of 480 pending frames covered\n"
                       "system refresh outcome: exchanged 1 attempts, 480 pending frames\n"
                       "system refresh outcome: no_needed_packets 1 attempts, 32 pending frames\n")

    def parse(self, output):
        from probe_relink import read_refresh
        read_refresh(output, dict(system=self.track))

    def test_forward_jump_does_not_credit_skipped_prefix(self):
        self.parse(self.output)
        summary = self.track["pre_mix_refresh"]
        self.assertEqual(summary["covered"], 256)
        self.assertEqual(summary["outcomes"]["no_needed_packets"]["pending"], 32)

    def test_no_attempts_need_no_summary(self):
        self.parse("")
        self.assertNotIn("pre_mix_refresh", self.track)

    def test_requires_matching_outcomes_resets_and_losses(self):
        for text in ("".join(self.output.splitlines(True)[:3]),
                     self.output.replace("resyncs 1", "resyncs 0"),
                     self.output.replace("0 marked, 1 forward", "1 marked, 0 forward"),
                     self.output.replace("256 of", "255 of"),
                     self.output.replace("480 pending", "481 pending").replace("512 pending", "513 pending")):
            with self.subTest(text=text), self.assertRaises(ValueError):
                self.parse(text)


class PressurePulseTests(unittest.TestCase):
    def test_advice_omits_ambiguous_gaps_and_preserves_measured_zero(self):
        from probe_relink import verify_boundary_advice

        row = dict(boundaries=dict(system=dict(reset=dict(gap=dict(status="ambiguous"))),
                                   microphone=dict(guard=dict(missing=1023, gap=dict(
                                       status="unique", frames=512, index=2, wait_ns=0)))))
        hint = ("Microphone pulse short guard at missing frame 1023 overlaps timestamp gap 2 "
                "(512 frames). Capture worker runnable wait 0 ns.")
        verify_boundary_advice("", hint, row)
        for out, err in ((hint, hint), ("", ""), ("", hint.replace("0 ns", "unavailable")),
                         ("", hint+"\n"+hint)):
            with self.assertRaises(ValueError):
                verify_boundary_advice(out, err, row)

    def test_shared_span_crosses_second_boundary_for_both_outputs(self):
        from probe_relink import pressure_rejection, pressure_seconds

        row = dict(exit=1, system=dict(expired=0, holes=20, underrun=0),
                   microphone=dict(expired=2, holes=20, underrun=0))
        header = ("Shared mix trace: 1 intervals, 0 omitted\n"
                  "Both inputs missing: 20 stereo frames\nShared mix gap: 0 starts 47990 for 20 frames\n")
        losses = [(10, 10), (10, 12), (0, 0)]
        success = header + "".join(f"Pulse second {i}: system missing {a}, microphone missing {b}, "
                                   f"both missing {a}\n" for i, (a, b) in enumerate(losses))
        pressure_seconds(success, row, False)
        self.assertEqual(row["shared_by_second"], [10, 10, 0])
        with self.assertRaises(ValueError):
            pressure_seconds(success.replace("both missing 10", "both missing 0"), row, False)
        failed = header + "".join(f"Rejected pulse second {i}: system missing {a}, markers 1, "
                                  f"microphone missing {b}, markers {int(i != 1)}\n"
                                  for i, (a, b) in enumerate(losses))
        failed += ("Rejected pulse reset system: candidate 47490, last active 47969, "
                   "first missing 47990, waveform matched, quiet 20 of 240\n"
                   "Rejected pulse reset microphone: none\nRejected pulse guard system: none\n"
                   "Rejected pulse guard microphone: last missing 48009, first active 48030\n")
        reason = "Incomplete or ambiguous pulse train"
        pressure_rejection(failed, reason, row)
        self.assertEqual(row["boundaries"]["system"]["reset"],
                         dict(missing=47990, quiet=20, shared=True, waveform_matched=True))
        self.assertEqual(row["boundaries"]["microphone"]["guard"],
                         dict(missing=48009, quiet=20, shared=True))
        for bad in (failed.replace("quiet 20", "quiet 19"), failed.replace("48009", "48008"),
                    failed.replace("47990, waveform matched, quiet 20", "47991, waveform matched, quiet 21"),
                    failed.replace("48030", "48250"), failed.replace("47490", "47900"),
                    failed.replace("reset system", "reset microphone")):
            with self.assertRaises(ValueError):
                pressure_rejection(bad, reason, row)
        self.assertEqual(row["rejected_markers"], [[1, 1], [1, 0], [1, 1]])
        for bad in (failed + "Pulse mix age 0: unavailable", failed.replace("second 1", "second 0"),
                    failed.replace("missing 12", "missing 11"), failed + "Pulse pair 0: invalid"):
            with self.assertRaises(ValueError):
                pressure_rejection(bad, reason, row)
        with self.assertRaises(ValueError):
            pressure_rejection(failed, "other failure", row)


class PulseAgeTests(unittest.TestCase):
    def test_signed_per_marker_clocks_and_distinct_blocks(self):
        from probe_relink import pulse_ages

        text = ("Pulse mix age 0: system 3000000 ns, microphone -2000000 ns\n"
                "Pulse mix age 1: system 900 ns, microphone 300 ns")
        pairs = [(0, 0, 240), (1, 48479, 48480)]
        self.assertEqual(pulse_ages(text, pairs), [[3000000, -2000000], [900, 300]])
        for bad in (text.splitlines()[0], text.replace("age 1", "age 0"),
                    text.replace("-2000000", "-2000100"), text+"\n"+text):
            with self.assertRaises(ValueError):
                pulse_ages(bad, pairs)


class EmptyAdviceTests(unittest.TestCase):
    def test_clip_to_both_ranges_and_keep_first_tie(self):
        from probe_relink import empty_advice

        output = ("system gap position: 0 starts -120 for 960 frames\n"
                  "system gap position: 1 starts 900 for 960 frames\n"
                  "system gap native: 0 packet 3 driver 1440, empty 1 chunks 600 frames at 448")
        line = ("System audio PipeWire empty buffers covered 512 of 960 frames in the widest input gap. "
                "Of those, 152 also fell in the longest mix gap.")
        args = ("system", "System audio", ("-120", "0"), 960, 480)
        self.assertEqual(empty_advice(output, line, *args), [512, 152])
        self.assertIsNone(empty_advice(output.replace("native: 0", "native: 1"), "", *args))
        for bad in ("", line.replace("152", "480"), line+"\n"+line):
            with self.assertRaises(ValueError):
                empty_advice(output, bad, *args)


class ReturnReadTests(unittest.TestCase):
    def test_pre_gain_positions_include_unread_and_missing_frames(self):
        line = ("System audio pre-gain readings at the raw return positions after gap 3 had "
                "420 left-only zeros, 2 right-only zeros, 4 both zero, 3 neither zero, "
                "5 missing and 46 unchecked frames.")
        self.assertEqual(return_read(line, "System audio", 3, 480),
                         dict(left=420, right=2, both=4, neither=3, missing=5, unchecked=46))
        for label, index, frames in (("Microphone", 3, 480), ("System audio", 2, 480),
                                     ("System audio", 3, 434)):
            with self.assertRaises(ValueError):
                return_read(line, label, index, frames)


class ReturnSpanTests(unittest.TestCase):
    log = """system zero packets: 4 retained, 0 omitted
system zero packet: 0 starts 0 for 480 frames, channels 3
system zero cycles: 0 packet 0 cycle 100, previous none, next 580 offset 0
system zero packet: 1 starts 2400 for 512 frames, channels 2, clock accepted
system zero cycles: 1 packet 3 cycle 2500, previous 1060 offset 960, next 3012 offset 0
system zero packet: 2 starts 2912 for 256 frames, channels 2
system zero cycles: 2 packet 4 cycle 3012, previous 2500 offset 0, next 3268 offset 0
system zero packet: 3 starts 3648 for 480 frames, channels 2
system zero cycles: 3 packet 6 cycle 3748, previous 3268 offset 0, next none"""

    def test_excludes_startup_silence_and_later_unrelated_zero_packets(self):
        self.assertEqual(return_span(self.log, "system", 3, 2400, 2), (768, 2))

    def test_rejects_omitted_shifted_or_unconfirmed_returns(self):
        for old, new in (("0 omitted", "1 omitted"), ("starts 2912", "starts 2913"),
                         ("256 frames, channels 2", "256 frames, channels 1"),
                         ("next 3268 offset 0", "next none"), ("packet 4 cycle", "packet 3 cycle")):
            with self.subTest(field=old), self.assertRaises(ValueError):
                return_span(self.log.replace(old, new), "system", 3, 2400, 2)


class SharedTraceTests(unittest.TestCase):
    def setUp(self):
        self.row = dict(first="system", shape="split", affected=[27000, 18000, 0, 9000],
                        system=dict(spans=[[6000, 33000]]), microphone=dict(spans=[[9000, 12000], [18000, 24000]]))
        self.output = ("Shared mix trace: 2 intervals, 0 omitted\n"
                       "Shared mix gap: 0 starts 9000 for 3000 frames\n"
                       "Shared mix gap: 1 starts 18000 for 6000 frames\n"
                       "Longest shared gap: 6000 stereo frames from 18000 at 48000 Hz\n"
                       "Longest gap on one or both inputs: 27000 stereo frames from 6000 at 48000 Hz")

    def test_last_microphone_return_during_a_longer_system_outage(self):
        text = (self.output + "\nMix interruptions (10 ms return): 1 confirmed, 0 unconfirmed, "
                "wait 27000 frames total, 27000 frames longest\nMix brief returns in confirmed waits: 0 frames"
                "\nLongest recovered wait in full mix at 48 kHz: start frame 6000, "
                "stable from frame 33000, 27000 missing, 0 briefly complete"
                "\nRecovered wait loss at 48 kHz: 18000 system only, 0 microphone only, 9000 both missing"
                "\nContinuous coverage after last miss in this wait (48 kHz mix frame): "
                "system 33000, microphone 24000")
        check_shared_spans(text, self.row)
        self.assertEqual(self.row["interruptions"]["input_returns"], dict(system=33000, microphone=24000))
        with self.assertRaisesRegex(ValueError, "source intervals"):
            check_shared_spans(text.replace("microphone 24000", "microphone 23999"), self.row)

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
