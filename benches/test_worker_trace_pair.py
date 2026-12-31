"""Validate the paired trial without a live daemon."""
import tempfile
import unittest

from worker_trace_pair import (NODES, Step, cadence, capture_window, counters, frame_count, group_delta, link_losses, match_edges,
                               parse_audio, parse_deadlines, parse_lookahead, parse_loopback, parse_mix, parse_origin,
                               latency_trials, placement, read_steps, tick_index, verify_mix, wait_edges)


def cycle(index, runs):
    return [{"type": "info", "count": index},
            {"type": "clock", "nsec": 10*index, "id": 8, "rate": "1/48000"},
            *[{"type": "follower", "name": name, "id": i, "xrun_count": value}
              for i, (name, value) in enumerate(zip(NODES, runs))]]


class WorkerTracePair(unittest.TestCase):
    def test_bounds_use_every_candidate_even_after_rounding_to_the_same_tick(self):
        from worker_trace_pair import unaligned_xruns
        rows = []
        # The two 10 ms stamps differ by a nanosecond but have the same tick.
        for i, stamp in enumerate([0, 10_000_000, 10_000_001, 20_000_000, 20_000_000,
                                   30_000_000, 40_000_000]):
            block = cycle(i, ([0, 1, 3, 5, 6, 6, 6][i], int(i > 2)))
            block[1]["nsec"] = stamp
            rows.extend(block)
        pairs = [(480, 960), (960, 1440), (0, 960), (480, 1920), (480, 800),
                 (960, 480), (480, 480), (480, 1440)]
        report = unaligned_xruns(rows, 0, 40_000_000, gap_pairs=dict.fromkeys(("system", "microphone"), pairs))
        system = report["gap_bounds"]["system"]
        self.assertEqual(system[0], dict(minimum=2, maximum=5, observations=[2, 2]))
        self.assertEqual(system[1], dict(minimum=0, maximum=1, observations=[2, 1]))
        self.assertEqual(system[2:7], [None]*5)
        self.assertEqual(system[7], dict(minimum=3, maximum=5, observations=[2, 1]))
        mic = report["gap_bounds"]["microphone"]
        self.assertEqual(mic[0], dict(minimum=1, maximum=1, observations=[2, 2]))
        self.assertEqual(mic[1], dict(minimum=0, maximum=0, observations=[2, 1]))

    def test_discard_skipped_edges_without_losing_unrelated_packet_bounds(self):
        from worker_trace_pair import ProfileBreak, uninterrupted_gap_bounds, unaligned_xruns

        rows = []
        for i, stamp in enumerate([10, 20, 20, 30, 40, 50, 60, 70, 80]):
            block = cycle(i + 23*(i >= 5), (i, 2*i))
            block[1]["nsec"] = stamp*1_000_000
            rows.extend(block)
        pairs = [(480, 960), (960, 1440), (1440, 1920), (2400, 2880),
                 (1440, 2880), (2880, 3360), (3360, 3360)]
        args = (rows, 0, 90_000_000)
        with self.assertRaises(ProfileBreak):
            unaligned_xruns(*args)

        def read():
            return uninterrupted_gap_bounds(*args, dict.fromkeys(("system", "microphone"), pairs))

        result = read()
        self.assertEqual(result["skips"], [dict(offset_ns=40_000_000, span_ns=10_000_000, missing=23)])
        left = result["gap_bounds"]["system"]
        self.assertEqual(left[0], dict(minimum=1, maximum=2, observations=[1, 2]))
        self.assertEqual(left[1], dict(minimum=1, maximum=2, observations=[2, 1]))
        self.assertEqual(left[2:5], [None]*3)
        self.assertEqual(result["gap_bounds"]["microphone"][5]["minimum"], 2)
        self.assertIsNone(left[-1])
        rows[-3]["nsec"] = 69_000_000
        with self.assertRaises(ProfileBreak):
            read()
        rows[-3]["nsec"] = 80_000_000
        rows[-1]["xrun_count"] = 0
        with self.assertRaisesRegex(ValueError, "follower"):
            read()

    def test_repeated_timestamps_use_only_unique_counter_boundaries(self):
        from worker_trace_pair import ProfileBreak, unaligned_xruns
        # Two adjacent repeated groups form the first bracket. The next
        # bracket shares only its left endpoint with the first.
        stamps = [1, 10, 20, 20, 30, 30, 30, 40, 50, 50, 65, 80]
        rows = []
        for i, stamp in enumerate(stamps):
            block = cycle(i, (8+i*i, 7+(i >= 1)+2*(i >= 11)))
            block[1]["nsec"] = stamp
            rows.extend(block)
        with self.assertRaises(ProfileBreak):
            counters(rows, 1, 80)
        summary = unaligned_xruns(rows, 1, 80)
        self.assertEqual(summary["repeated_edges"], 4)
        self.assertEqual(summary["xruns"], dict(system=121, microphone=3))
        self.assertEqual(summary["repeat_windows"], dict(count=2, edges=9, span_ns=55,
                                                         xruns=dict(system=99, microphone=0)))
        self.assertEqual(summary["outside_xruns"], dict(system=22, microphone=3))
        for lower, upper in [(1, 10), (20, 80), (1, 50)]:
            with self.assertRaises(ValueError):
                unaligned_xruns(rows, lower, upper)
        rows[-1]["xrun_count"] = 0
        with self.assertRaises(ValueError):
            unaligned_xruns(rows, 1, 80)

    def test_coverage_and_tones_use_the_same_mix_origin(self):
        from channel_mix import loss_blocks
        raw = [(200000,) * 4] * 250
        raw[51] = (0, 0, 200000, 200000)
        decoded = raw.copy()
        decoded[52] = (0, 200000, 200000, 0)
        mix = dict(frames=120000, system=482, microphone=0)
        text = "mix-start 5\nmix-gap system 24484 24966\n"
        result = loss_blocks(text, mix, raw, decoded)
        self.assertEqual(result["system"], dict(full=1, partial=2, weak_mix=2, weak_mp4=3,
                                                intact_weak_mix=0, intact_weak_mp4=0, changed=1))
        self.assertEqual(result["microphone"]["intact_weak_mp4"], 1)
        for bad in (text.replace("24966", "24965"), text + "mix-gap system 24965 24966\n"):
            with self.assertRaises(ValueError):
                loss_blocks(bad, mix, raw, decoded)
        decoded[51] = decoded[50]
        with self.assertRaises(ValueError):
            loss_blocks(text, mix, raw, decoded)

    def test_wait_and_weakness_share_positions_only_on_the_same_source(self):
        from channel_mix import loss_blocks
        raw = [(200000,) * 4] * 250
        raw[50] = (0, 0, 0, 0)
        raw[51] = (0, 200000, 0, 0)
        mix = dict(frames=120000, system=512, microphone=512, both=512)
        text = "mix-start 50\n"
        for name in ("system", "microphone"):
            text += f"mix-gap {name} 24066 24578\nraw-gap {name} 0 24066\n"
        for delay, expected in [(None, 0), (9999999, 0), (10000000, 464)]:
            steps = {k: [Step(1, 2, 480, 512, 0, delay)] for k in ("system", "microphone")}
            indices = dict(system={1: 2, 2: 3}, microphone={1: 1, 2: 1})
            offsets = {}
            link_losses(text, steps, mix, indices, offsets=offsets)
            result = loss_blocks(text, mix, raw, raw, offsets=offsets)
            self.assertEqual(result["system"]["weak_wait"], expected)
            self.assertEqual(result["system"]["weak_rise"], 464)
            self.assertEqual(result["system"]["rise_frames"], 512)
            self.assertEqual(result["microphone"]["weak_missing"], 512)
            self.assertEqual(result["microphone"]["weak_rise"], 0)

    def test_compare_exact_positions_not_route_totals(self):
        text = ("mix-start 1000\nmix-gap system 1000 1020\nmix-gap microphone 1010 1030\n"
                "raw-gap system 0 990\nraw-gap system 1 1012\nraw-gap microphone 0 1010\n")
        steps = dict(system=[Step(1, 2, 480, 25, 0, 5000000), Step(2, 3, 480, 4, 0, 0)],
                     microphone=[Step(1, 2, 480, 20, 0, None)])
        mix = dict(system=20, microphone=20, frames=480, both=10)
        ticks = dict(system={1: 2, 2: 3, 3: 3}, microphone={1: 0, 2: 1})
        result = link_losses(text, steps, mix, ticks)
        self.assertEqual(result["system"], dict(unmatched=4, ambiguous=3, unknown=0, flat=1,
                                                rise=12, rise_half_wait=12, rise_wait_unknown=0,
                                                rise_peak_wait_ns=5000000))
        self.assertEqual(result["microphone"]["rise_wait_unknown"], 20)
        self.assertEqual(result["both_rise"], 2)
        missing = link_losses(text, steps, mix, {})
        self.assertEqual(missing["system"]["unknown"], 13)
        self.assertIsNone(missing["system"]["rise_peak_wait_ns"])
        for bad in (text.replace("system 0 990", "system 1 990"), text.replace("1000 1020", "999 1019"),
                    text.replace("1010 1030", "1011 1031"), text.replace("1010 1030", "1010 1029"),
                    text + "mix-gap system 1010 1011\n"):
            with self.subTest(text=bad), self.assertRaises(ValueError):
                link_losses(bad, steps, mix, ticks)

    def test_mixer_omission_has_no_capture_edge(self):
        text = "mix-start 0\nmix-gap system 1 17\n"
        result = link_losses(text, dict(system=[], microphone=[]),
                             dict(system=16, microphone=0, frames=480, both=0), {})
        self.assertEqual(result["system"]["unmatched"], 16)
        self.assertEqual(result["both_rise"], 0)

    def test_generated_aac_report_matches_mix(self):
        mix = dict(frames=144000, both=2560)
        line = "loopback 144000 384 1234 2560 192000 50 189000"
        self.assertEqual(parse_loopback(line, mix)["rms_millionths"], [192000, 50, 189000])
        clean = parse_loopback("loopback 144000 384 900 0 0 0 0", dict(mix, both=0))
        self.assertIsNone(clean["rms_millionths"])
        for bad in (line.replace("144000", "143999"), line.replace("384", "1024"),
                    line.replace("1234", "200001"), line.replace("2560", "2561"),
                    line.replace("2560", "0"), line + "\n" + line):
            with self.subTest(text=bad), self.assertRaises(ValueError):
                parse_loopback(bad, mix)

    def test_outer_clocks_and_duplicate_rounded_endpoint(self):
        records = []
        for n, stamp in enumerate([9999999, 10000000, 20000000, 30000001]):
            row = cycle(n, (n, n))
            row[1]["nsec"] = stamp
            records.extend(row)
        track = [Step(480, 960, 480, 10, 0, None), Step(960, 1440, 480, 10, 0, 11000000)]
        tracks = dict(system=track, microphone=track)
        text = "mix-start 0\n" + "".join(
            f"raw-gap {k} 0 50\nraw-gap {k} 1 100\nmix-gap {k} 50 60\nmix-gap {k} 100 110\n"
            for k in tracks)
        mix = dict(frames=480, system=20, microphone=20, both=20)
        result = capture_window(records, tracks, text, mix)
        self.assertEqual(result["system"]["matched"], 1)
        self.assertEqual(result["links"]["both_rise"], 10)
        self.assertEqual(result["links"]["longest"], dict(frames=10, both_rise=0))
        full = capture_window(records[4:], tracks, text, mix)
        self.assertEqual(full["links"]["longest"], dict(frames=10, both_rise=10))
        self.assertEqual(full["system"]["matched"], 2)
        self.assertEqual(full["system"]["waits"]["full"]["gap_rises"], 1)
        with self.assertRaises(ValueError):
            capture_window(records[:8] + records[12:], tracks, text, mix)
        with self.assertRaises(ValueError):
            capture_window(records, dict(tracks, system=track + [Step(1440, 20, 480, 0, 0, None)]), text, mix)

    def test_encoder_threads_are_matched_before_adding_deltas(self):
        start = (0, 1, {1: (100, 200, 3), 2: (800, 600, 7), 3: (1, 1, 1)})
        end = (101, 104, {2: (840, 670, 8), 1: (150, 260, 8), 3: (1, 1, 1)})
        self.assertEqual(group_delta(start, end), dict(threads=3, active=2, cpu_ns=90, wait_ns=130,
                                                        slices=6, inner_ns=100, outer_ns=104))
        for bad in [(1, 2, end[2]), (101, 104, {1: (100, 200, 3)}),
                    (101, 104, {**end[2], 1: (99, 260, 8)}), (101, 104, {**end[2], 2: (841, 599, 8)}),
                    (101, 104, {**end[2], 3: (1, 2)})]:
            with self.subTest(snapshot=bad), self.assertRaises(ValueError):
                group_delta(start, bad)

    def test_latency_requests_cross_both_priorities_and_cpus(self):
        trials = latency_trials()
        self.assertEqual(trials[:6], trials[6:][::-1])
        cases = set()
        for i, (frames, nice) in enumerate(trials, 1):
            worker, encoder = placement({3, 7}, "shared", i, block_size=6)
            self.assertEqual(worker, encoder)
            cases.add((frames, nice, worker))
        self.assertEqual(cases, {(f, n, c) for f in (960, 1024, 2048) for n in (0, 19) for c in (3, 7)})

    def test_delta_inside_both_reads(self):
        data = cycle(0, (0, 0)) + cycle(1, (3, 1)) + cycle(2, (3, 3)) + cycle(3, (9, 9))
        self.assertEqual(counters(data, 9, 21),
                         dict(cycles=2, span_ns=10, system=0, microphone=2))

    def test_incomplete_counts_never_become_zero(self):
        a = cycle(1, (3, 2))
        b = cycle(2, (3, 3))
        for tail in [[], b[:-1], b + b[-1:], cycle(3, (3, 3)), cycle(2, (3, 1)),
                     b[:-1] + [dict(b[-1], id=7)]]:
            with self.assertRaises((ValueError, KeyError)):
                counters(a + tail, 0, 40)

    def test_libtest_prefix_and_separate_tracks(self):
        result = parse_audio("test example ... pair polls 86 peak_other_ns 76\n"
                             "pair system 80 120000 0 0 0 80\n"
                             "pair microphone 79 119488 1 512 0 79\nok")
        self.assertEqual(result["system"]["missing"], 0)
        self.assertEqual(result["microphone"]["missing"], 512)

    def test_match_only_same_input_inside_observed_cycles(self):
        data = cycle(1, (5, 3)) + cycle(2, (6, 3))
        data[1]["nsec"], data[5]["nsec"] = 10000000, 20000000
        events = {"system": [Step(480, 960, 512, 512, 0, 320), Step(960, 1400, 512, 120, 0, 500)],
                  "microphone": [Step(480, 960, 512, 512, 0, None)]}
        result = counters(data, 0, 30000000, events)["gaps"]
        self.assertEqual(result["system"], dict(rise=1, flat=0, unknown=1,
                                                frames_with_rise=512, peak_wait_ns=320))
        self.assertEqual(result["microphone"], dict(rise=0, flat=1, unknown=0,
                                                    frames_with_rise=0, peak_wait_ns=None))

    def test_repeated_rounded_clocks_and_resets_are_unknown(self):
        rows = [(stamp, i, 1, {NODES[0]: (1, i)}) for i, stamp in
                enumerate((10000000, 10000001, 20000000, 30000000))]
        result = match_edges(tick_index(rows, NODES[0]), [(480, 960, 512, None), (1440, 960, 512, 1)])
        self.assertEqual(result["unknown"], 2)
        self.assertIsNone(result["peak_wait_ns"])

    def test_steps_require_a_complete_chain_and_declared_loss(self):
        audio = dict(system=dict(packets=1, gaps=0, missing=0),
                     microphone=dict(packets=3, gaps=1, missing=512))
        lines = "step microphone 1000 2024 512 512 75 -\nstep microphone 2024 2536 512 0 123 0\n"
        items = read_steps(lines, audio)["microphone"]
        self.assertEqual(items[0], Step(1000, 2024, 512, 512, 75, None))
        self.assertEqual(items[1].wait, 0)
        for bad in ("", lines + lines, lines.replace("512 512", "512 511"),
                    lines.replace("2024 2536", "2025 2536"), lines.replace("512 0", "0 0")):
            with self.assertRaises(ValueError):
                read_steps(bad, audio)

    def test_timing_thresholds_follow_previous_packet_length(self):
        index = {1: 4, 2: 4, 3: 5, 4: 5, 5: 5, 6: None}
        steps = [Step(1, 2, 480, 0, 14999999, 4999999),
                 Step(2, 3, 480, 240, 15000000, 5000000),
                 Step(3, 4, 240, 0, 7500000, 5000000),
                 Step(4, 5, 480, 0, 0, None),
                 Step(5, 6, 480, 0, 99999999, 99999999)]
        result = cadence(index, steps)
        self.assertEqual(result, dict(matched=4, wait_samples=3, wait_peak_ns=5000000,
                                     dispatch_peak_ns=15000000, min_frames=240, max_frames=480,
                                     half_wait=2, full_wait=1, long_dispatch=2,
                                     long_gaps=1, long_rises=1))
        self.assertIsNone(cadence(index, steps[-2:])["wait_peak_ns"])

    def test_wait_comparison_uses_matched_edges_and_packet_duration(self):
        steps = [Step(0, 1, 480, 0, 0, 4999999), Step(1, 2, 480, 0, 0, 5000000),
                 Step(2, 3, 480, 512, 0, 9999999), Step(3, 4, 240, 32, 0, 5000000),
                 Step(4, 5, 480, 12, 0, None), Step(5, 6, 480, 8, 0, 10000000),
                 Step(6, 7, 480, 8, 0, None)]
        bins = wait_edges({0: 0, 1: 0, 2: 2, 3: 2, 4: 3, 5: 5, 6: None}, steps)
        self.assertEqual(bins["short"], dict(edges=1, rises=0, gaps=0, gap_rises=0))
        self.assertEqual(bins["half"], dict(edges=2, rises=1, gaps=1, gap_rises=0))
        for key in ("full", "unmeasured"):
            self.assertEqual(bins[key], dict(edges=1, rises=1, gaps=1, gap_rises=1))

    def test_encoder_progress_excludes_unfinished_lines(self):
        with tempfile.TemporaryFile() as f:
            f.write(b"frame=5\nfps=30\nframe=10")
            f.flush()
            self.assertEqual(frame_count(f), 5)
            f.write(b"0\n")
            f.flush()
            self.assertEqual(frame_count(f), 100)

    def test_placement_reverses_the_worker_without_assuming_contiguous_cpus(self):
        order = ["shared", "separate", "separate", "shared"] * 2
        self.assertEqual([placement({3, 7, 10}, mode, i)
                          for i, mode in enumerate(order, 1)],
                         [(3, 3), (3, 7), (3, 7), (3, 3),
                          (7, 7), (7, 3), (7, 3), (7, 7)])
        self.assertIsNone(placement({3}, "encode", 1))
        with self.assertRaises(ValueError):
            placement({3}, "shared", 1)

    def test_omission_is_charged_to_the_selected_input_only(self):
        result = parse_mix("mix 144000 0 512 0 512 -\n")
        verify_mix(result, "skip-microphone")
        for mode in ("idle", "skip-system", "pause"):
            with self.assertRaises(ValueError):
                verify_mix(result, mode)

    def test_verified_recovery_distinguishes_zero_delay_from_unknown(self):
        result = parse_mix("mix 144000 2560 2560 2560 0 0\n")
        verify_mix(result, "pause")
        with self.assertRaises(ValueError):
            verify_mix(dict(result, recovery=None), "pause")
        for bad in ("mix 144000 4 1 2 0 0", "mix 480 480 480 0 0 -",
                    "mix 480 0 0 0 0 0", "mix 481 0 0 0 0 -"):
            with self.assertRaises(ValueError):
                parse_mix(bad)

    def test_replay_checks_late_frames_separately_from_gaps(self):
        rows = "deadline 30 0 0 0 0 0 0\ndeadline 60 0 0 0 0 0 0\n"
        held = "deadline 30 1 0 512 0 0 512\ndeadline 60 1 0 992 0 0 992\n"
        self.assertEqual(parse_deadlines(rows + held, "idle")["30-held"]["late_microphone"], 512)
        for bad in (rows, rows + held * 2, rows + held.replace("0 0 512", "0 0 511"),
                    rows + held.replace("0 0 992", "0 0 993")):
            with self.assertRaises(ValueError):
                parse_deadlines(bad, "idle")
        gaps = "deadline 30 0 480 480 480 0 0\ndeadline 60 0 480 480 480 0 0\n"
        self.assertEqual(parse_deadlines(gaps, "pause")["60"]["both"], 480)
        with self.assertRaises(ValueError):
            parse_deadlines(gaps.replace("480 0 0", "481 0 0"), "pause")

    def test_loaded_mix_reports_real_loss_but_rejects_injection_or_short_runs(self):
        sample = parse_mix("mix 143520 480 512 64 0 -")
        for mode in ("shared", "separate"):
            verify_mix(sample, mode)
            for invalid in (dict(sample, skipped=512), dict(sample, frames=119520)):
                with self.assertRaises(ValueError):
                    verify_mix(invalid, mode)
        with self.assertRaises(ValueError):
            verify_mix(sample, "idle")

    def test_lookahead_no_loss_and_unavailable_are_distinct(self):
        normal = parse_deadlines("deadline 30 0 0 0 0 0 0\ndeadline 60 0 0 512 0 0 0", "shared")
        complete = "lookahead 30 0 0 0 0 0 0\n"
        missed = "lookahead 60 - 0 512 0 0 0\n"
        rows = parse_lookahead(complete + missed, normal)
        self.assertEqual(rows["30"]["complete_from_ms"], 0)
        self.assertIsNone(rows["60"]["complete_from_ms"])
        edge = "lookahead 30 11 0 32 0 0 32\n"
        self.assertEqual(parse_lookahead(edge + missed, normal)["30"]["complete_from_ms"], 11)
        for bad in (complete, complete + edge + missed, edge.replace("11", "51") + missed,
                    complete + missed.replace("-", "50"), edge.replace("11", "0") + missed,
                    complete + missed.replace("512", "480"), edge.replace("11", "-") + missed):
            with self.assertRaises(ValueError):
                parse_lookahead(bad, normal)

    def test_origin_requires_both_media_rates_and_signed_differences(self):
        data = "".join(f"deadline {fps} 0 0 0 0 0 0\nlookahead {fps} 0 0 0 0 0 0\n"
                       for fps in (30, 60))
        deadlines = parse_deadlines(data, "shared")
        limits = parse_lookahead(data, deadlines)
        media = "".join("media-" + line for line in data.splitlines(True))
        header = "origin -321 -100 -512\n"
        result = parse_origin(data + header + media, deadlines, limits)
        self.assertEqual(result["mic_minus_system_frames"], -512)
        self.assertEqual(result["callback_minus_media_ns"], -321)
        self.assertEqual(result["deadlines"], deadlines)
        for bad in (header, media, header * 2 + media, header + media.split("media-deadline 60")[0],
                    "origin 0 0 0\n" + media.replace("30 0 0 0 0 0 0\nmedia-deadline", "30 1 1 0 0 1 0\nmedia-deadline")):
            with self.assertRaises(ValueError):
                parse_origin(bad, deadlines, limits)


class ChannelMix(unittest.TestCase):
    def test_channel_placement_pairs(self):
        from worker_trace_pair import channel_load_trials
        from channel_mix import ROUTES
        rows = channel_load_trials()
        self.assertCountEqual(rows, [(name, mode) for name in ROUTES for mode in ("shared", "separate")])
        for i in range(0, len(rows), 2):
            first, second = rows[i:i+2]
            self.assertEqual(first[0], second[0])
            a, b = [placement({5, 7}, rows[j][1], j+1) for j in (i, i+1)]
            self.assertEqual(a[0], b[0])
            self.assertNotEqual(a[1], b[1])
            self.assertEqual(first[1], "shared" if i % 4 == 0 else "separate")


    def test_reject_wrong_speaker_missing_tail_and_late_recovery(self):
        from channel_mix import compare

        def trial(weak, side=1):
            return [tuple(0 if i in weak and c == side else 100000 for c in range(4)) for i in range(300)]

        raw = trial(range(55, 67))
        row = {"channel": "system-FR"}
        compare(raw, trial(range(56, 68)), row)
        self.assertEqual(row["decoded"]["tail"], 230)
        for bad in (trial(range(55, 67), 0), trial(range(55, 69)), trial([]), raw[:-1],
                    trial([*range(55, 67), 99]), trial(range(55, 300))):
            with self.assertRaises(ValueError):
                compare(raw, bad, {"channel": "system-FR"})

    def test_sustained_requires_a_contiguous_weak_tail_on_the_requested_channel(self):
        from channel_mix import compare
        clean = [(100000,) * 4] * 300
        raw = clean[:60] + [(100000, 100000, 0, 100000)] * 240
        row = dict(channel="microphone-FL", sustained=True)
        compare(raw, raw, row)
        self.assertEqual(row["decoded"]["tail"], 0)
        for bad in (clean, raw[:-3] + clean[-3:], raw[:120] + clean[120:121] + raw[121:]):
            with self.assertRaises(ValueError):
                compare(raw, bad, row)

    def test_tone_order_padding_and_reference_indices(self):
        from channel_mix import amplitudes, reference
        import math
        import struct
        block = b"".join(struct.pack("<ff", .25 * math.sin(6*t), .125 * math.cos(16*t))
                         for t in (math.tau*i/480 for i in range(480)))
        text = "channel-mix 0 250000 0 0 125000\n"
        self.assertEqual(amplitudes(block + bytes(8), 480), reference(text, 480))
        with self.assertRaises(ValueError):
            reference(text * 2, 960)
        with self.assertRaises(ValueError):
            amplitudes(block + bytes(8192), 480)
