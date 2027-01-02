"""Validate the Full HD stream layout and bounded scheduling interval."""
import copy
import io
import json
import unittest
from unittest.mock import patch

import full_hd_capture as hd


class MinuteTests(unittest.TestCase):
    def test_cli_capture_attempts_bound_external_observations(self):
        from worker_clock import capture_attempt

        line = "PipeWire capture worker lifetime: elapsed 800 ns, CPU 55 ns, runnable wait 34 ns, timeslices 5"
        window = dict(outer_ns=799, cpu_ns=50, wait_ns=34, slices=4)
        self.assertIsNone(capture_attempt(""))
        self.assertEqual(capture_attempt(line, window=window)["runtime_ns"], 55)
        zero = "Interrupted "+line.replace("34 ns", "0 ns")+" (kernel wait accounting may be off)"
        self.assertEqual(capture_attempt(zero, interrupted=True)["runnable_wait_ns"], 0)
        for key in window:
            with self.assertRaisesRegex(ValueError, "shorter"):
                capture_attempt(line, window=window | {key: 900})
        for invalid in (line+"\n"+line, zero, line.replace("34 ns", "0 ns"), line+" trailing"):
            with self.assertRaises(ValueError):
                capture_attempt(invalid)

    def test_numbered_period_control_needs_unforced_paired_capture(self):
        options = dict(paired_workers=True, numbered_returns=True, trace_cycles=True, aac_edits=True,
                       decode_audio_gaps=True, extra_encoder=True, encoder_nice=0)
        with patch.object(hd, "ExitStack", side_effect=RuntimeError("start trial")):
            for period in (128, 256):
                with self.assertRaisesRegex(RuntimeError, "start trial"):
                    hd.trial(None, None, None, None, {}, player_frames=period, **options)
                for bad in (dict(paired_workers=False), dict(server_pause_ms=10), dict(trace_encoder=True),
                            dict(player_pause_ms=5), dict(decode_audio_gaps=False), dict(aac_edits=False)):
                    with self.assertRaises(ValueError):
                        hd.trial(None, None, None, None, {}, player_frames=period, **(options | bad))
                with self.assertRaises(ValueError):
                    hd.trial(None, None, None, period, {}, player_frames=period, **options)

    def test_temporary_request_must_shorten_explicit_playback(self):
        for baseline, middle in ((128, 128), (256, 256), (256, 512), (384, 128)):
            with self.assertRaisesRegex(ValueError, "single temporary player"):
                hd.trial(None, None, None, None, {}, player_frames=baseline, temporary_player=middle,
                         trace_cycles=True, aac_edits=True, decode_audio_gaps=True)

    def test_encoder_clock_survives_player_schedule_with_worker_sampling(self):
        options = dict(player_frames=256, temporary_player=128, player_first=True, recorder_lock=True,
                       paired_workers=True, numbered_returns=True, trace_cycles=True, aac_edits=True,
                       decode_audio_gaps=True, trace_encoder=True, extra_encoder=True)
        with patch.object(hd, "ExitStack", side_effect=RuntimeError("start trial")):
            with self.assertRaisesRegex(RuntimeError, "start trial"):
                hd.trial(None, None, None, None, {}, **options)
            for bad in (dict(extra_encoder=False), dict(trace_cycles=False), dict(reference_pause=True)):
                with self.assertRaises(ValueError):
                    hd.trial(None, None, None, None, {}, **(options | bad))

    def test_driver_trace_requires_continuous_short_period(self):
        for quantum, options in ((None, {}), (128, {}), (256, dict(trace_cycles=True)),
                                 (None, dict(trace_cycles=True, temporary_player=128))):
            with self.assertRaisesRegex(ValueError, "driver timers"):
                hd.trial(None, None, None, quantum, {}, trace_driver_timers=True, **options)

    @patch("full_hd_capture.verify_files", return_value=[{"video_packets": 1}])
    @patch("full_hd_capture.observe")
    def test_timer_failure_does_not_hide_broken_profile_or_skip_files(self, observe, decode):
        points = [(1, 2, (1, 2, 3)), (10, 12, (2, 3, 4))]
        graph = {"Dummy-Driver": [42]}
        for broken in (False, True):
            observe.side_effect = hd.ProfileBreak(4, 4, 1) if broken else None
            report = {}
            with self.assertRaises(hd.ProfileBreak if broken else ValueError):
                hd.finish(report, "folder", io.StringIO("[]"), graph, points, 128, "", False, None,
                          driver_log=hd.Path("missing") / "timer.log")
            self.assertIn("driver_timer_error", report)
            self.assertEqual(report["files"], decode.return_value)
            self.assertEqual("discontinuity" in report, broken)
            self.assertEqual(report["stage"], "profile" if broken else "driver timers")

    @patch("full_hd_capture.verify_files", return_value=[])
    @patch("full_hd_capture.observe", side_effect=hd.ProfileBreak(4, 4, 1))
    @patch("driver_deadlines.inspect", return_value={"requests": 9})
    def test_timer_evidence_survives_strict_rejection(self, audit, observe, decode):
        points = [(1, 2, (1, 2, 3)), (10, 12, (2, 3, 4))]
        report = {"audio_server_pause": {"offset_ns": 2}}
        with patch.object(hd.Path, "open", return_value=io.StringIO("")) as log:
            with self.assertRaises(hd.ProfileBreak):
                hd.finish(report, "folder", io.StringIO("[]"), {"Dummy-Driver": [42]}, points, 128, "", False,
                          None, driver_log=hd.Path("timer.log"))
        audit.assert_called_once_with(log.return_value, [], 42, 2, 10, report["audio_server_pause"],
                                      graph={"Dummy-Driver": [42]})
        self.assertEqual(report["driver_deadlines"], audit.return_value)
        decode.assert_called_once()


    def test_ordinary_summary_requires_both_trace_headers_absent(self):
        system = "system gap trace: 0 intervals, 0 omitted\n"
        both = system + system.replace("system", "microphone")
        self.assertFalse(hd.verify_gap_trace("", False))
        self.assertTrue(hd.verify_gap_trace(both, True))
        for text, traced in ((system, False), (system, True), (both, False), (both+system, True), ("", True)):
            with self.assertRaises(ValueError):
                hd.verify_gap_trace(text, traced)
        for option in (dict(trace_cycles=True), dict(recorder_nice=0), dict(aac_edits=True)):
            with self.assertRaisesRegex(ValueError, "ordinary recording"):
                hd.trial(None, None, None, None, {}, no_gap_trace=True, **option)

    @patch("full_hd_capture.verify_files", return_value=[{"video_packets": 1}])
    def test_unprofiled_decode_preserves_unknown_graph_counters(self, decode):
        before = (10, 12, (1, 2, 3))
        after = (57_000_000_012, 57_000_000_015, (11, 2, 30))
        result = {}
        hd.finish_ordinary(result, "folder", [before, after])
        decode.assert_called_once_with("folder")
        self.assertEqual(result, dict(stage="complete", profiler=False, files=decode.return_value,
                                      capture_schedule=dict(inner_ns=57_000_000_000, outer_ns=57_000_000_005,
                                                            cpu_ns=10, wait_ns=0, slices=27)))
        with self.assertRaises(ValueError):
            hd.finish_ordinary(result, "folder", [before, (40, 42, (2, 3, 4))])
        self.assertEqual(result["stage"], "capture counters")
        decode.side_effect = ValueError("bad MP4")
        with self.assertRaisesRegex(ValueError, "bad MP4"):
            hd.finish_ordinary(result, "folder", [before, after])
        self.assertEqual(result["stage"], "decoding")

    @patch("full_hd_capture.verify_files", return_value=[{"video_packets": 300}])
    def test_truncated_trace_keeps_independent_checks_but_fails_the_take(self, decode):
        points = [(10, 12, (1, 2, 3)), (57_000_000_012, 57_000_000_015, (11, 2, 30))]
        text = ("system input: 100 packets, forward gaps 67,\n"
                "system gap trace: 64 intervals, 3 omitted\n"
                "system gap positions: 64 from mix start\n"
                "microphone gap trace: 0 intervals, 0 omitted\n"
                + "".join(f"system gap cycles: {i} to {i+256}, missing 128 input frames\n"
                          for i in range(0, 64*256, 256)))
        report = {}
        with self.assertRaisesRegex(ValueError, "incomplete recorder gap trace"):
            hd.finish_ordinary(report, "folder", points, packet_text=text)
        decode.assert_called_once_with("folder")
        self.assertEqual(report["stage"], "packet clocks")
        self.assertEqual(report["omitted_gaps"], dict(system=3, microphone=0))
        self.assertEqual(report["capture_schedule"]["wait_ns"], 0)
        self.assertEqual(report["files"], decode.return_value)
        self.assertNotIn("packet_clocks", report)
        broken = {}
        with self.assertRaisesRegex(ValueError, "gap total"):
            hd.finish_ordinary(broken, "folder", points, packet_text=text.replace("67,", "66,"))
        self.assertNotIn("omitted_gaps", broken)
        self.assertEqual(broken["stage"], "packet clocks")
        decode.side_effect = ValueError("bad MP4")
        with self.assertRaisesRegex(ValueError, "bad MP4"):
            hd.finish_ordinary(report, "folder", points, packet_text=text)
        self.assertEqual(report["stage"], "decoding")

    def test_recorder_only_clock_check_excludes_profiler_and_untraced_modes(self):
        for options in (dict(no_gap_trace=True), dict(trace_cycles=True), dict(trace_wakeups=True),
                        dict(capture_slice="native"), dict(paired_workers=True), dict(reference_pause=True)):
            with self.subTest(options=options), self.assertRaises(ValueError):
                hd.trial(None, None, None, None, {}, packet_clocks_only=True, **options)

    def test_packet_clock_lock_keeps_one_explicit_player_and_plain_aac(self):
        for frames in (128, 256, 512):
            for locked in (False, True):
                with self.subTest(frames=frames, locked=locked), patch.object(
                        hd, "ExitStack", side_effect=RuntimeError("start trial")):
                    with self.assertRaisesRegex(RuntimeError, "start trial"):
                        hd.trial(None, None, None, None, {}, packet_clocks_only=True,
                                 recorder_lock=locked, player_frames=frames)
        settings = dict(packet_clocks_only=True, recorder_lock=True, player_frames=128)
        for bad in (dict(player_frames=None), dict(player_frames=64), dict(aac_edits=True),
                    dict(player_first=True), dict(temporary_player=128), dict(lock_period=True),
                    dict(capture_slice="native", extra_encoder=True, encoder_nice=0),
                    dict(packet_clocks_only=False), dict(no_gap_trace=True)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                hd.trial(None, None, None, None, {}, **(settings | bad))

    def test_locked_player_profile_requires_full_aac_review_and_steady_playback(self):
        options = dict(recorder_lock=True, trace_cycles=True, decode_audio_gaps=True, player_frames=128)
        with patch.object(hd, "ExitStack", side_effect=RuntimeError("start trial")):
            with self.assertRaisesRegex(RuntimeError, "start trial"):
                hd.trial(None, None, None, None, {}, **options)
            for bad in (dict(trace_cycles=False), dict(decode_audio_gaps=False), dict(player_frames=None),
                        dict(server_pause_ms=10), dict(aac_edits=True), dict(reference_pause=True),
                        dict(player_first=True), dict(paired_workers=True), dict(packet_clocks_only=True)):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    hd.trial(None, None, None, None, {}, **(options | bad))
            with self.assertRaises(ValueError):
                hd.trial(None, None, None, 128, {}, **options)

    def test_packet_clock_slice_is_fixed_from_startup_with_normal_encoder(self):
        settings = dict(packet_clocks_only=True, extra_encoder=True, encoder_nice=0, player_frames=128)
        with self.assertRaisesRegex(ValueError, "stable slice"):
            hd.trial(None, None, None, None, {}, capture_slice="short", **settings)
        for mode in ("inherited", "native"):
            with self.subTest(mode=mode), patch.object(hd, "ExitStack", side_effect=RuntimeError("start trial")):
                with self.assertRaisesRegex(RuntimeError, "start trial"):
                    hd.trial(None, None, None, None, {}, capture_slice=mode, **settings)
                for bad in (dict(encoder_batch=True), dict(encoder_nice=10), dict(extra_encoder=False),
                            dict(aac_edits=True), dict(server_pause_ms=1), dict(trace_cycles=True)):
                    with self.assertRaises(ValueError):
                        hd.trial(None, None, None, None, {}, capture_slice=mode, **(settings | bad))

    def test_numbered_compact_xruns_compare_only_stable_startup_slices(self):
        settings = dict(compact_xruns=True, numbered_returns=True, player_frames=128, extra_encoder=True,
                        expect_first="system", encoder_nice=0)
        with patch.object(hd, "ExitStack", side_effect=RuntimeError("start trial")):
            for mode in ("inherited", "native"):
                options = dict(settings, capture_slice=mode)
                with self.assertRaisesRegex(RuntimeError, "start trial"):
                    hd.trial(None, None, None, None, {}, **options)
                for bad in (dict(capture_slice="short"), dict(capture_slice="100us"), dict(encoder_fps=24),
                            dict(encoder_batch=True), dict(extra_encoder=False), dict(encoder_nice=10),
                            dict(expect_first="microphone"), dict(player_frames=256), dict(numbered_returns=False),
                            dict(recorder_lock=True), dict(player_pause_ms=10), dict(no_profiler=True),
                            dict(compact_xruns=False, compact_gap_tail=True)):
                    with self.subTest(mode=mode, bad=bad), self.assertRaises(ValueError):
                        hd.trial(None, None, None, None, {}, **(options | bad))

    def test_cycle_only_slice_control_needs_matched_workload(self):
        settings = dict(trace_cycles=True, extra_encoder=True, encoder_nice=0, player_frames=128,
                        expect_first="system")
        for mode in ("inherited", "native", "short", "100us"):
            with self.subTest(mode=mode), patch.object(hd, "ExitStack", side_effect=RuntimeError("start trial")):
                options = dict(settings, capture_slice=mode)
                with self.assertRaisesRegex(RuntimeError, "start trial"):
                    hd.trial(None, None, None, None, {}, **options)
                for bad in (dict(encoder_batch=True), dict(encoder_fps=25), dict(encoder_nice=10),
                            dict(player_frames=256), dict(capture_slice="invalid"), dict(trace_encoder=True),
                            dict(expect_first="microphone"), dict(trace_driver_timers=True), dict(aac_edits=True),
                            dict(packet_clocks_only=True), dict(no_profiler=True), dict(decode_audio_gaps=True)):
                    with self.subTest(change=bad), self.assertRaises(ValueError):
                        hd.trial(None, None, None, None, {}, **(options | bad))

        for change in (dict(paired_workers=True), dict(trace_cycles=False, no_gap_trace=True, no_profiler=True)):
            with self.assertRaisesRegex(ValueError, "slice comparison"):
                hd.trial(None, None, None, None, {}, capture_slice="100us", **(settings | change))

    def test_unprofiled_rejects_missing_ordinary_mode_and_graph_claims(self):
        for quantum, options in ((None, {}), (128, dict(no_gap_trace=True)),
                                 (None, dict(no_gap_trace=True, trace_cycles=True)),
                                 (None, dict(no_gap_trace=True, gst_aac=True)),
                                 (None, dict(no_gap_trace=True, paired_workers=True)),
                                 (None, dict(no_gap_trace=True, server_pause_ms=1))):
            with self.subTest(options=options), self.assertRaises(ValueError):
                hd.trial(None, None, None, quantum, {}, no_profiler=True, **options)

    def test_priority_prefix_requires_a_normal_controller_and_never_raises_priority(self):
        from cut_pressure import Load, priority_prefix
        with (patch("cut_pressure.os.getpriority", return_value=0) as nice,
              patch("cut_pressure.os.sched_getscheduler", return_value=hd.os.SCHED_OTHER) as policy):
            self.assertEqual(priority_prefix(None), [])
            nice.assert_not_called()
            for target in (0, 10, 19):
                self.assertEqual(priority_prefix(target), ["nice", "-n", str(target)])
            for target in (False, 10.0, "10", -1, 1, 20):
                with self.assertRaises(ValueError):
                    priority_prefix(target)
            nice.return_value = 1
            with self.assertRaises(ValueError):
                priority_prefix(10)
            nice.return_value = 0
            policy.return_value = hd.os.SCHED_BATCH
            with self.assertRaises(ValueError):
                priority_prefix(0)
            with patch("cut_pressure.os.sched_getaffinity", return_value={0, 1}):
                with self.assertRaisesRegex(ValueError, "requires an encoder"):
                    Load(None, 0, False, 128, unpinned=True, encoder_nice=0)

    def test_batch_changes_only_the_external_policy_and_checks_every_thread(self):
        from cut_pressure import priority_prefix
        from worker_trace_pair import check_encoder_nice
        with (patch("cut_pressure.os.getpriority", return_value=0),
              patch("cut_pressure.os.sched_getscheduler", return_value=hd.os.SCHED_OTHER) as policy):
            self.assertEqual(priority_prefix(0, batch=True), ["chrt", "--batch", "0"])
            for other in (None, 10, 19, False):
                with self.assertRaises(ValueError):
                    priority_prefix(other, batch=True)
            encoder = hd.SimpleNamespace(pid=31, poll=lambda: None)
            tasks = [hd.Path(f"/proc/31/task/{tid}") for tid in (31, 32)]
            policy.side_effect = lambda tid: hd.os.SCHED_BATCH if tid == 31 else hd.os.SCHED_OTHER
            with self.assertRaisesRegex(ValueError, "policy"):
                check_encoder_nice(encoder, tasks, 0, batch=True)
            policy.side_effect = None
            policy.return_value = hd.os.SCHED_BATCH
            check_encoder_nice(encoder, tasks, 0, batch=True)
            with self.assertRaisesRegex(ValueError, "policy"):
                check_encoder_nice(encoder, tasks, 0)

    def test_priority_check_includes_capture_and_every_encoder_thread(self):
        from cut_pressure import Load
        load = Load.__new__(Load)
        load.encoder_nice = 10
        load.encoder_batch = False
        load.worker = hd.Path("/proc/21/task/22")
        load.allowed = load.capture = load.external = {0, 1}
        load.handles = {hd.Path(f"/proc/31/task/{i}"): None for i in (31, 32)}
        load.encoder = hd.SimpleNamespace(pid=31, poll=lambda: None)
        cli = hd.SimpleNamespace(pid=21, poll=lambda: None)
        values = {0: 0, 21: 0, 22: 0, 31: 10, 32: 10}
        with (patch("cut_pressure.os.sched_getaffinity", return_value=load.allowed),
              patch("cut_pressure.os.sched_getscheduler", return_value=hd.os.SCHED_OTHER),
              patch("cut_pressure.os.getpriority", side_effect=lambda _, tid: values[tid])):
            load.check(cli, load.worker)
            for tid in values:
                values[tid] += 1
                with self.assertRaisesRegex(ValueError, "priority"):
                    load.check(cli, load.worker)
                values[tid] -= 1

    def test_only_the_external_source_changes_cadence(self):
        from cut_pressure import encoder_source
        for fps in (25, 30):
            self.assertEqual(encoder_source(fps), f"testsrc2=size=1920x1080:rate={fps}")
        for bad in (0, False, 30.0, "25", 60):
            with self.assertRaises(ValueError):
                encoder_source(bad)
        self.assertEqual(hd.FPS, 30)

    def test_recording_advice_checks_each_input_and_the_output_stream(self):
        sizes = dict(system=dict(packets=5, min_frames=128, max_frames=512),
                     microphone=dict(packets=5, min_frames=128, max_frames=1024))
        output = "".join(f"{name} input: 5 packets, forward gaps 1,\n"
                         f"{name} missing frames: expired 0, holes 128, underrun 0\n"
                         for name in sizes)
        hint = ("System audio: longest packet was 512 frames with a 960-frame request "
                "(10.67 ms vs 20.00 ms requested). Keep your source playing. "
                "Pause other low-latency playback or increase the player's buffer if available. "
                "A larger buffer may add delay.\n")
        result = hd.recording_hints(output, hint, sizes)
        self.assertEqual(result["system"], dict(request=960, maximum=512, shown=True))
        self.assertEqual(result["microphone"], dict(request=960, maximum=1024, shown=False))
        note = ("--lock-quantum asks PipeWire to keep the current period, which may already be short. "
                "Adjust playback before starting the next recording, then compare packet sizes and gaps.\n")
        self.assertEqual(hd.recording_hints(output, hint+note, sizes, recorder_lock=True), result)
        for stdout, stderr, locked in ((output, hint, True), (output, hint+note*2, True),
                                      (output, hint+note, False), (output+note, hint, True),
                                      (output.replace("holes 128", "holes 0"), note, True)):
            with self.assertRaisesRegex(ValueError, "recorder lock advice"):
                hd.recording_hints(stdout, stderr, sizes, recorder_lock=locked)
        for wrong in ("", hint*2, hint.replace("512", "128"), hint.replace("960", "512"),
                      hint.replace("System audio", "Microphone")):
            with self.assertRaises(ValueError):
                hd.recording_hints(output, wrong, sizes)
        for bad in (output + hint, output.replace("holes 128", "holes 0"),
                    output.replace("gaps 1", "gaps 0"), output.replace("gaps 1", "gaps 5")):
            with self.assertRaises(ValueError):
                hd.recording_hints(bad, hint, sizes)

    @patch("lite_cpu.current_group", return_value=hd.Path("/private"))
    @patch("pathlib.Path.read_text")
    def test_require_shared_quota_and_complete_statistics(self, read, group):
        stats = "nr_periods 12\nnr_throttled 4\nthrottled_usec 50\n"
        read.side_effect = ["max 100000", stats]
        sample = hd.quota_sample(7, 8)
        group.assert_called_once_with(7, 8)
        self.assertIsNone(sample.quota_us)
        self.assertEqual(sample.period_us, 100000)
        self.assertEqual(sample.values["nr_throttled"], 4)
        for lines in (["0 1"], ["100 0"], ["max"], ["max 10", "usage_usec 3"],
                      ["25 100", stats.replace("50", "-1")]):
            read.side_effect = lines
            self.assertIsNone(hd.quota_sample(7, 8))
        group.side_effect = ValueError("different CPU groups")
        self.assertIsNone(hd.quota_sample(7, 8))

    def test_quota_brackets_capture_samples_without_disclosing_absolute_values(self):
        points = [(12, 13, (1, 2, 3)), (60, 62, (4, 5, 6))]
        values = dict(nr_periods=7, nr_throttled=3, throttled_usec=29)
        first = hd.QuotaSample(hd.Path("/private"), 20000, 100000, 9, 11, values)
        last = first._replace(start=63, end=65, values=dict(nr_periods=11, nr_throttled=4, throttled_usec=39))
        self.assertEqual(hd.quota_report(first, last, points),
                         dict(quota_us=20000, period_us=100000, inner_ns=52, outer_ns=56,
                              nr_periods=4, nr_throttled=1, throttled_usec=10))
        self.assertEqual(hd.quota_report(first, last._replace(values=values), points)["nr_throttled"], 0)
        self.assertIsNone(hd.quota_report(None, last, points))
        self.assertIsNone(hd.quota_report(first._replace(end=13), last, points))
        for bad in [None, last._replace(group=hd.Path("/other")), last._replace(quota_us=None),
                    last._replace(period_us=50000), last._replace(start=61), last._replace(end=62),
                    last._replace(values=dict(values, nr_throttled=2))]:
            self.assertIsNone(hd.quota_report(first, bad, points))

    def test_player_latency_belongs_to_the_connected_playback_node(self):
        def node(name="pw-play", serial=12, latency="128/48000"):
            props = {"node.name": name, "object.serial": serial, "node.latency": latency}
            return dict(type="PipeWire:Interface:Node", id=3, info=dict(props=props))

        capture = node("ruststudio-system", 13, "960/48000")
        self.assertEqual(hd.playback_request([capture, node()], (3, 12), 128), "128/48000")
        for rows in ([], [node(), node()], [node(serial=11)], [dict(node(), id=4)],
                     [node(latency=None)], [node(latency="128/44100")], [node(latency="960/48000")]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                hd.playback_request([capture, *rows], (3, 12), 128)

    def test_latency_requests_require_both_distinct_nodes(self):
        def node(name, latency="960/48000"):
            return dict(type="PipeWire:Interface:Node", info=dict(props={"node.name": name, "node.latency": latency}))

        system, mic = map(node, hd.NODES)
        self.assertEqual(hd.capture_requests([dict(type="PipeWire:Interface:Client"),
                                              node("pw-play", None), mic, system]),
                         dict.fromkeys(hd.NODES, "960/48000"))
        for nodes in ([system], [system, system, mic], [system, node(hd.NODES[1], None)],
                      [node(hd.NODES[0], "512/48000"), mic]):
            with self.assertRaises(ValueError):
                hd.capture_requests(nodes)

    def test_observed_input_lengths_are_independent_of_requested_latency(self):
        text = ("system input: 3 packets, forward gaps 0,\n"
                "system packet sizes: 1536 raw frames, 0 rejected frames, min 512, max 512, 0 changes\n"
                "microphone input: 2 packets, forward gaps 0,\n"
                "microphone packet sizes: 384 raw frames, 128 rejected frames, min 128, max 256, 1 changes\n")
        sizes = hd.input_sizes(text)
        self.assertEqual(sizes["system"]["min_frames"], 512)
        self.assertEqual(sizes["microphone"], dict(packets=2, raw=384, rejected_frames=128,
                                                   min_frames=128, max_frames=256, size_changes=1))
        for bad in (text+text, text.replace("1536", "1535"), text.replace("128 rejected", "385 rejected"),
                    text.replace("1 changes", "0 changes"), text.replace("2 packets", "0 packets")):
            with self.assertRaises(ValueError):
                hd.input_sizes(bad)

    def test_segment_starts_on_keyframe_at_native_size(self):
        info = dict(streams=[dict(codec_name="h264", width=1920, height=1080, time_base="1/48000"),
                             dict(codec_name="aac", channels=2, sample_rate="48000", nb_frames="1",
                                  time_base="1/48000")],
                    packets=[dict(stream_index=i, pts=0, dts=0, duration=d, flags="K_")
                             for i, d in enumerate((1600, 1024))])
        self.assertEqual(hd.validate_tracks(info, 1), dict(video_packets=1, audio_packets=1))
        for collection, i, key, value in (("streams", 0, "width", 1280), ("streams", 1, "channels", 1),
                                          ("packets", 0, "flags", "__"), ("packets", 1, "pts", 10)):
            bad = copy.deepcopy(info)
            bad[collection][i][key] = value
            with self.assertRaises(ValueError):
                hd.validate_tracks(bad, 1)
        with self.assertRaises(ValueError):
            hd.validate_tracks(info, 2)

    def test_only_count_cycles_between_worker_samples(self):
        graph = {name: (i, 100+i) for i, name in enumerate(("Dummy-Driver", *hd.NODES))}
        first, last = (10, 20, (0, 0, 1)), (57_000_000_020, 57_000_000_040, (20, 5, 4))
        rows = []
        for i, stamp in enumerate((19, 20, 56_000_000_020, last[0]+1)):
            rows.extend([dict(type="info", count=i), dict(type="clock", id=0, duration=256,
                                                         nsec=stamp, rate="1/48000")])
            for name in hd.NODES:
                rows.append(dict(type="follower", name=name, id=graph[name][0], xrun_count=i))
        report = hd.observe(rows, graph, first, last, 256)
        self.assertEqual((report["xruns"], report["cycles"], report["slices"]), ([1, 1], 2, 3))
        for i, key, value in [(5, "duration", 128), (6, "id", 3), (9, "nsec", 30)]:
            bad = copy.deepcopy(rows)
            bad[i][key] = value
            with self.assertRaises(ValueError):
                hd.observe(bad, graph, first, last, 256)

    def test_negotiated_periods_count_transitions_in_worker_window(self):
        graph = {name: (i, 100+i) for i, name in enumerate(("Dummy-Driver", *hd.NODES))}
        first, last = (10, 20, (0, 0, 1)), (57_000_000_020, 57_000_000_040, (20, 5, 4))
        rows = []
        for i, (stamp, frames) in enumerate([(19, 64), (20, 480), (100, 256), (200, 256),
                                               (last[0], 480), (last[0]+1, 128)]):
            rows.extend([dict(type="info", count=i),
                         dict(type="clock", id=0, duration=frames, nsec=stamp, rate="1/48000")])
            for name in hd.NODES:
                rows.append(dict(type="follower", name=name, id=graph[name][0], xrun_count=i))
        report = hd.observe(rows, graph, first, last, None)
        self.assertEqual(report["periods"], [dict(frames=256, cycles=2), dict(frames=480, cycles=2)])
        self.assertEqual(report["period_changes"], 2)
        self.assertEqual(report["xruns"], [3, 3])
        for key, value in [("duration", 0), ("duration", True), ("duration", 2**32), ("id", 1)]:
            bad = copy.deepcopy(rows)
            bad[5][key] = value
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                hd.observe(bad, graph, first, last, None)

    @patch("full_hd_capture.verify_worker", return_value=dict(mean_ms=1, over_budget=0,
           max_queue_ms=1, slowest_index=1, slowest_ms=2, video_ms=1, audio_ms=1, mux_ms=0))
    @patch("full_hd_capture.take_report")
    def test_mixer_union_counts_each_frame_once(self, timing, worker):
        timing.return_value = dict(system=128, microphone=256, both=64, repeats=3, peak_ms=8, over=0)
        text = ("PipeWire 1080p30: 1800 output frames, 3 repeated, 1 capture queue drops,\n"
                "PipeWire source: 1920x1080 VideoFormat::RGB, 1801 conversions in 60045.000 ms")
        self.assertEqual(hd.recording(text)["missing"], 320)
        with self.assertRaises(ValueError):
            hd.recording(text.replace("1800", "1799"))
        with self.assertRaises(ValueError):
            hd.recording(text.replace("1920x1080", "1280x720"))
        with self.assertRaises(ValueError):
            hd.recording(text.replace("VideoFormat::RGB", "VideoFormat::RGBA"))
        with self.assertRaises(ValueError):
            hd.recording(text.replace("VideoFormat::RGB", "RGB"))


class InterruptedProfile(unittest.TestCase):
    @patch("full_hd_capture.verify_files", return_value=[{"video_packets": 300}])
    def test_decode_still_runs_and_profiling_still_fails(self, verify):
        graph = {name: (i, i+10) for i, name in enumerate(("Dummy-Driver", *hd.NODES))}
        points = [(100, 120, (0, 0, 0)), (60_000_000_120, 60_000_000_140, (1, 1, 1))]
        for step, delta in [(2, 1000), (1, -20)]:
            rows = []
            for index, stamp in [(5, 1000), (5+step, 1000+delta)]:
                rows.extend([dict(type="info", count=index),
                             dict(type="clock", id=0, duration=128, nsec=stamp, rate="1/48000")])
                for name in hd.NODES:
                    rows.append(dict(type="follower", name=name, id=graph[name][0], xrun_count=index))
            report = dict(capture=dict(missing=128))
            with self.assertRaises(hd.ProfileBreak):
                hd.finish(report, "folder", io.StringIO(json.dumps(rows)), graph, points, 128, "", True, None)
            self.assertEqual(report["discontinuity"].pop("schedule"), dict(
                inner_ns=60_000_000_000, outer_ns=60_000_000_040, cpu_ns=1, wait_ns=1, slices=1))
            steps = report["discontinuity"].pop("steps")
            self.assertEqual(steps, dict(previous=None, following=None, failed=dict(
                sequence=step, clock_ns=delta, position=None, cycle=None, driver_signal_ns=None)))
            self.assertEqual(report, dict(stage="profile", capture=dict(missing=128), files=verify.return_value,
                                         discontinuity=dict(offset_ns=880, clock_step_ns=delta, sequence_step=step)))
        self.assertEqual(verify.call_count, 2)

    @patch("full_hd_capture.verify_files", return_value=[])
    def test_second_failure_explains_missing_counters_without_replacing_first_repeat(self, verify):
        points = [(10, 20, (0, 0, 1)), (58_000_000_020, 58_000_000_040, (20, 5, 4))]

        def check(outcome):
            report = {}
            original = hd.ProfileBreak(120, 120, 1)
            with (patch("full_hd_capture.observe", side_effect=original),
                  patch("worker_trace_pair.unaligned_xruns", side_effect=[outcome]),
                  self.assertRaises(hd.ProfileBreak) as raised):
                hd.finish(report, "folder", io.StringIO("[]"), {}, points, 128, "", False, None)
            self.assertIs(raised.exception, original)
            self.assertEqual(report["stage"], "profile")
            broken = report["discontinuity"]
            self.assertEqual((broken["offset_ns"], broken["clock_step_ns"], broken["sequence_step"]), (100, 0, 1))
            self.assertNotIn("unaligned", broken)
            return broken["counter_rejection"]

        self.assertEqual(check(hd.ProfileBreak(140, 130, 2)), dict(
            reason="another discontinuity", offset_ns=120, clock_step_ns=-10, sequence_step=2))
        self.assertEqual(check(ValueError("follower discontinuity")), dict(reason="follower discontinuity"))
        for error in (KeyError("private input"), ValueError("unexpected details")):
            self.assertEqual(check(error), dict(reason="incomplete counter evidence"))
        self.assertEqual(check(dict(span_ns=54_999_999_999)),
                         dict(reason="short observation", span_ns=54_999_999_999))
        self.assertEqual(verify.call_count, 5)

    @patch("full_hd_capture.verify_files", return_value=[])
    def test_only_interior_repeats_preserve_unaligned_counter_deltas(self, verify):
        graph = {name: (i, 100+i) for i, name in enumerate(("Dummy-Driver", *hd.NODES))}
        points = [(10, 20, (0, 0, 1)), (58_000_000_020, 58_000_000_040, (20, 5, 4))]
        rows = []
        for i, stamp in enumerate([19, 20, 100, 100, 100, 200, 57_000_000_020, 59_000_000_000]):
            rows.extend([dict(type="info", count=i),
                         dict(type="clock", id=0, duration=128, nsec=stamp, rate="1/48000")])
            for j, name in enumerate(hd.NODES):
                rows.append(dict(type="follower", name=name, id=graph[name][0], xrun_count=i*(j+1)))

        def partial(records):
            report = {}
            with self.assertRaises(hd.ProfileBreak):
                hd.finish(report, "folder", io.StringIO(json.dumps(records)), graph, points, 128, "", False, None)
            self.assertEqual(report["stage"], "profile")
            self.assertNotIn("worker", report)
            self.assertNotIn("cycles", report)
            self.assertEqual(report["discontinuity"]["schedule"], dict(
                inner_ns=58_000_000_000, outer_ns=58_000_000_030, cpu_ns=20, wait_ns=5, slices=3))
            return report["discontinuity"].get("unaligned")

        self.assertEqual(partial(rows), dict(observations=6, repeated_edges=2, span_ns=57_000_000_000,
                                             xruns=dict(system=5, microphone=10),
                                             repeat_windows=dict(count=1, edges=4, span_ns=180,
                                                                 xruns=dict(system=4, microphone=8)),
                                             outside_xruns=dict(system=1, microphone=2)))
        for i, key, value in [(5, "nsec", 100), (21, "nsec", 57_000_000_020), (21, "nsec", 99),
                              (20, "count", 6), (22, "xrun_count", 0), (25, "nsec", 300)]:
            bad = copy.deepcopy(rows)
            bad[i][key] = value
            with self.subTest(index=i, key=key, value=value):
                self.assertIsNone(partial(bad))
        self.assertIsNone(partial(rows[:22]+rows[23:]))

    @patch("full_hd_capture.verify_files", return_value=[])
    def test_broken_schedule_never_hides_or_clears_the_profile_failure(self, verify):
        first = (1, 20, (10, 15, 2))
        stop = 55_000_000_020
        values = (11, 15, 3)
        self.assertEqual(hd.capture_schedule(first, (stop, stop+5, values)),
                         dict(inner_ns=55_000_000_000, outer_ns=55_000_000_024, cpu_ns=1, wait_ns=0, slices=1))
        for last in [(stop-1, stop, values), (stop, stop-1, values), (stop, stop, (9, 15, 3)),
                     (stop, stop, (11, 14, 3)), (stop, stop, (11, 15, 2)), (stop, stop, (11, 15)),
                     (stop, stop, (True, 15, 3)), (stop, stop, (2**64, 15, 3))]:
            report = {}
            with self.subTest(sample=last), patch("full_hd_capture.observe", side_effect=hd.ProfileBreak(60, 60, 1)):
                with self.assertRaises(hd.ProfileBreak):
                    hd.finish(report, "folder", io.StringIO("[]"), {}, [first, last], 128, "", True, None)
                self.assertNotIn("schedule", report["discontinuity"])
                self.assertNotIn("worker", report)
                self.assertEqual(report["stage"], "profile")
                self.assertEqual(report["files"], [])

    def test_input_order_follows_creation_serial_not_node_id(self):
        system, mic = hd.NODES
        graph = {mic: (4, 95), system: (10, 90)}
        self.assertEqual(hd.first_input(graph), "system")
        graph[mic] = (4, 85)
        self.assertEqual(hd.first_input(graph), "microphone")
        for value in (90, -1, 0, None, True, 2**64):
            graph[mic] = (4, value)
            with self.assertRaises(ValueError):
                hd.first_input(graph)

    def test_repeated_clock_keeps_relative_driver_steps_without_reordering(self):
        records = []
        for i, stamp in enumerate([1, 100, 300, 300, 400, 500]):
            records.extend([dict(type="info", count=i+17),
                            dict(type="clock", id=4, nsec=stamp, cycle=13+i,
                                 position=[0, 128, 384, 384, 512, 640][i]),
                            dict(type="driver", id=4, status="finished", signal=9999+5*i)])
        error = hd.ProfileBreak(300, 300, 1)
        def context():
            return hd.clock_context(records, 100, 400, error)
        self.assertEqual(context()["failed"], dict(sequence=1, clock_ns=0, position=0, cycle=1,
                                                   driver_signal_ns=5))
        self.assertEqual(context()["previous"]["position"], 256)
        self.assertEqual(context()["following"]["clock_ns"], 100)
        records[10]["cycle"] = False
        records[11]["id"] = 5
        self.assertIsNone(context()["failed"]["cycle"])
        self.assertIsNone(context()["failed"]["driver_signal_ns"])
        self.assertIsNone(hd.clock_context(records, 301, 400, error))

    @staticmethod
    def packet_evidence():
        from test_full_hd_cycles import LOG
        from test_full_hd_pairs import pair_log
        text = LOG.replace("2000/2000", "2880000/2880000").replace("1480/2000", "2879480/2880000")
        text += "\nMicrophone EMPTY declarations for 520 missing mix frames. Covered 0, outside 520, unknown 0."
        text += pair_log("system", 0) + pair_log("microphone", 1)
        text += "microphone gap widths: prior packet 480 to 480 frames, one length 0, multiple lengths 1, other 0"
        text += ("\nmicrophone raw gap runnable wait: below prior duration 1 gaps 960 frames, "
                 "at least prior duration 0 gaps 0 frames, unavailable 0 gaps 0 frames")
        return text

    @patch("full_hd_capture.verify_files", return_value=[dict(video_packets=300)])
    def test_full_driver_break_retains_packets_and_rejects_cycle_attribution(self, verify):
        from recording_xruns import DriverTickBreak

        graph = {name: (i, 100+i) for i, name in enumerate(("Dummy-Driver", *hd.NODES))}
        points = [(0, 500_000_000, (0, 0, 0)), (58_000_000_000, 58_000_000_010, (1, 0, 1))]
        text = self.packet_evidence()
        sizes = dict(packets=10, min_frames=480, max_frames=480, rejected_frames=0)
        for name in ("system", "microphone"):
            text += (f"\n{name}: test, rejected 0, latest rate unavailable"
                     f"\n{name} clock rejections: 0 retained, 0 omitted, 0 omitted frames")
        for stamp, delta in [(100, 0), (1_000_000_000, 1), (59_000_000_000, -1_000_000)]:
            stamps = [100, 1_000_000_000, 57_000_000_000, 59_000_000_000]
            stamps.insert(stamps.index(stamp)+1, stamp+delta)
            records = []
            for i, ns in enumerate(stamps):
                records.extend([dict(type="info", count=i),
                                dict(type="clock", id=0, duration=480, rate="1/48000", nsec=ns),
                                dict(type="driver", id=0)])
                for name in hd.NODES:
                    records.append(dict(type="follower", name=name, id=graph[name][0], xrun_count=i))
            # The playback analysis also uses profiles(), before cycle attribution.
            report = dict(input_sizes=dict(system=sizes, microphone=sizes), locks=[])
            with (self.subTest(player=True, stamp=stamp, delta=delta),
                  patch("full_hd_lock.capture_periods", return_value=(256, 128)),
                  self.assertRaises(DriverTickBreak)):
                hd.finish(report, "folder", io.StringIO(json.dumps(records)), graph, points, None, text, True,
                          None, temporary_player=128, phase_points=points)
            self.assertEqual(report["files"], verify.return_value)
            self.assertEqual(report["stage"], "temporary player")
            self.assertEqual(report["discontinuity"]["scope"], "input_ticks")
            self.assertNotIn("cycles", report)
            self.assertNotIn("temporary", report)
            self.assertEqual(report["rejections"]["system"]["rows"], [])
            self.assertIsNone(report["packets"]["microphone"]["gaps"][0]["xrun_delta"])
            for raw in (text, text.replace("worker: 0", "worker: 1"), self.packet_evidence()):
                report = dict(input_sizes=dict(system=sizes, microphone=sizes))
                with self.subTest(stamp=stamp, delta=delta), self.assertRaises(DriverTickBreak):
                    hd.finish(report, "folder", io.StringIO(json.dumps(records)), graph, points, None, raw, True, None)
                self.assertEqual(report["files"], verify.return_value)
                self.assertEqual(report["stage"], "cycles")
                self.assertNotIn("cycles", report)
                self.assertIn("worker", report)
                self.assertEqual(report["discontinuity"], dict(scope="input_ticks", offset_ns=stamp-500_000_000,
                                                               clock_step_ns=delta, tick_step=-48 if delta < 0 else 0))
                if raw == text:
                    self.assertEqual(report["rejections"]["system"]["rows"], [])
                    self.assertIsNone(report["packets"]["microphone"]["gaps"][0]["xrun_delta"])
                elif raw == self.packet_evidence():
                    self.assertIn("rejection_error", report)
                else:
                    self.assertIn("packet_error", report)
                    self.assertNotIn("packets", report)

    @patch("full_hd_capture.verify_files", return_value=[])
    def test_broken_profile_keeps_rejected_deliveries_without_clock_counts(self, verify):
        sizes = dict(packets=10, min_frames=480, max_frames=480)
        text = self.packet_evidence() + """
system: test, rejected 1, latest rate unavailable
system clock rejections: 1 retained, 0 omitted, 0 omitted frames
system clock rejection: packet 3 starts 0 for 480 frames, cycle 48000, steps start 0 cycle 0, reasons none, empty none
microphone: test, rejected 0, latest rate unavailable
microphone clock rejections: 0 retained, 0 omitted, 0 omitted frames"""
        points = [(0, 10, (0, 0, 0)), (2_000_000_000, 2_000_000_001, (1, 1, 1))]
        for after, step in ((140, 2), (110, 1), (130, 1)):
            for sample in (text, text.replace("packet 3 starts", "packet 10 starts")):
                report = dict(input_sizes=dict(system=dict(sizes, rejected_frames=480),
                                              microphone=dict(sizes, rejected_frames=0)))
                error = hd.ProfileBreak(130, after, step)
                with (patch("full_hd_capture.observe", side_effect=error),
                      self.assertRaises(hd.ProfileBreak) as raised):
                    hd.finish(report, "folder", io.StringIO("[]"), {}, points, 128, sample, True, None)
                self.assertIs(raised.exception, error)
                self.assertNotIn("cycles", report)
                self.assertIn("files", report)
                if sample == text:
                    row, = report["rejections"]["system"]["rows"]
                    self.assertEqual(row["packet"], 3)
                    self.assertIsNone(row["observations"])
                    self.assertEqual(report["rejections"]["microphone"]["rows"], [])
                else:
                    self.assertNotIn("rejections", report)
                    self.assertIn("rejection_error", report)

    @patch("full_hd_capture.verify_files", return_value=["checked"])
    def test_profile_failure_preserves_verified_unions_and_rejects_partial_summaries(self, verify):
        sizes = dict(packets=10, min_frames=480, max_frames=480)
        text = self.packet_evidence() + """
system: test, rejected 1, latest rate unavailable
system clock rejections: 1 retained, 0 omitted, 0 omitted frames
system clock rejection: packet 3 starts 0 for 480 frames, cycle 48000, steps start 0 cycle 0, reasons none, empty none
microphone: test, rejected 0, latest rate unavailable
microphone clock rejections: 0 retained, 0 omitted, 0 omitted frames
System audio rejected packets covered 480 distinct frame positions within the recording. Of these, 0 were missing from this input in the mix."""
        points = [(0, 10, (0, 0, 0)), (2_000_000_000, 2_000_000_001, (1, 1, 1))]
        for sample in (text, text.replace("0 were missing", "1 were missing"),
                       text+"\nSystem audio repeat coverage at packet 3: invalid"):
            report = dict(gap_trace=True, input_sizes=dict(system=dict(sizes, rejected_frames=480),
                                                           microphone=dict(sizes, rejected_frames=0)))
            error = hd.ProfileBreak(130, 140, 2)
            with (patch("full_hd_capture.observe", side_effect=error), self.assertRaises(hd.ProfileBreak) as raised):
                hd.finish(report, "folder", io.StringIO("[]"), {}, points, 128, sample, True, None)
            self.assertIs(raised.exception, error)
            self.assertEqual(report["files"], ["checked"])
            self.assertEqual(report["stage"], "profile")
            self.assertNotIn("cycles", report)
            if sample == text:
                self.assertEqual(report["rejected_mix"], dict(system=dict(positions=480, missing=0)))
                self.assertEqual(report["repeat_mix"], dict(system=[], microphone=[]))
            else:
                self.assertEqual(report["rejection_error"], "inconsistent rejection coverage")
                self.assertNotIn("rejected_mix", report)
                self.assertNotIn("repeat_mix", report)
        self.assertEqual(verify.call_count, 3)

    @patch("full_hd_capture.verify_files", return_value=[])
    def test_repeated_ticks_keep_verified_mix_returns_without_xrun_assignment(self, verify):
        text = self.packet_evidence() + """
Mix interruptions (10 ms return): 1 confirmed, 0 unconfirmed, wait 520 frames total, 520 frames longest
Mix brief returns in confirmed waits: 0 frames
Longest recovered wait in full mix at 48 kHz: start frame 200, stable from frame 720, 520 missing, 0 briefly complete
Recovered wait loss at 48 kHz: 0 system only, 520 microphone only, 0 both missing
Continuous coverage after last miss in this wait (48 kHz mix frame): system uninterrupted, microphone 720"""
        report = {}
        points = [(100, 120, (0, 0, 0)), (200, 210, (1, 1, 1))]
        with (patch("full_hd_capture.observe", side_effect=hd.ProfileBreak(130, 130, 1)),
              self.assertRaises(hd.ProfileBreak)):
            hd.finish(report, "folder", io.StringIO("[]"), {}, points, 128, text, True, None)
        self.assertNotIn("cycles", report)
        self.assertEqual(report["packets"]["interruptions"]["input_returns"], dict(system=None, microphone=720))
        self.assertIsNone(report["packets"]["microphone"]["gaps"][0]["xrun_delta"])

    @patch("full_hd_capture.verify_files", return_value=[])
    def test_discontinuous_clock_keeps_only_independent_packet_evidence(self, verify):
        text = self.packet_evidence()
        for sample in (text, text.replace("worker: 0", "worker: 1"), text.replace("outside 520", "outside 0")):
            report = {}
            points = [(100, 120, (0, 0, 0)), (200, 210, (1, 1, 1))]
            with patch("full_hd_capture.observe", side_effect=hd.ProfileBreak(130, 130, 1)):
                with self.assertRaises(hd.ProfileBreak):
                    hd.finish(report, "folder", io.StringIO("[]"), {}, points, 128, sample, True, None)
            self.assertEqual(report["stage"], "profile")
            self.assertNotIn("cycles", report)
            self.assertNotIn("worker", report)
            if sample == text:
                mic = report["packets"]["microphone"]
                self.assertNotIn("xruns", mic)
                self.assertEqual(mic["ready_pairs"]["gap"]["measured"], 0)
                self.assertEqual(mic["gap_widths"]["multiple"], 1)
                self.assertEqual(mic["raw_gap_waits"]["below"], dict(gaps=1, frames=960))
                self.assertIsNone(report["packets"]["system"]["gap_widths"])
                self.assertEqual(mic["losses"], [dict(start=200, frames=520, gap=0, status="unaligned")])
                gap, = mic["gaps"]
                self.assertIsNone(gap["xrun_delta"])
                self.assertEqual(gap["wait_ns"], 250)
                self.assertEqual(gap["dispatch"]["cpu_ns"], 9000)
                self.assertNotIn("signals", gap["dispatch"])
            else:
                self.assertIn("packet_error", report)
                self.assertNotIn("packets", report)
        self.assertEqual(verify.call_count, 3)

        # The trace clocks cover 48480 and 49920 ticks. Repeated readings
        # of the latter give bounds, while the packet report stays unaligned.
        records = []
        graph = {name: (i, 100+i) for i, name in enumerate(("Dummy-Driver", *hd.NODES))}
        for i, stamp in enumerate([100, 1_010_000_000, 1_040_000_000, 1_040_000_000, 57_000_000_100]):
            records.extend([dict(type="info", count=i),
                            dict(type="clock", id=0, duration=480, rate="1/48000", nsec=stamp)])
            for name in hd.NODES:
                records.append(dict(type="follower", name=name, id=graph[name][0], xrun_count=i))
        points = [(0, 10, (0, 0, 0)), (58_000_000_000, 58_000_000_010, (1, 0, 1))]
        report = {}
        with self.assertRaises(hd.ProfileBreak):
            hd.finish(report, "folder", io.StringIO(json.dumps(records)), graph, points, None, text, True, None)
        self.assertEqual(report["discontinuity"]["unaligned"]["gap_bounds"],
                         dict(system=[], microphone=[dict(minimum=1, maximum=2, observations=[1, 2])]))
        local = report["discontinuity"]["unaligned"]["local"]
        self.assertEqual(local["windows"]["microphone"], [None])
        self.assertEqual(local["mix_frames"]["unknown"], 520)
        self.assertIsNone(report["packets"]["microphone"]["gaps"][0]["xrun_delta"])
        self.assertNotIn("cycles", report)
        self.assertEqual(verify.call_count, 4)

    @patch("full_hd_capture.verify_files", return_value=[])
    def test_unique_local_windows_preserve_the_strict_failure(self, verify):
        text = self.packet_evidence()
        graph = {name: (i, 100+i) for i, name in enumerate(("Dummy-Driver", *hd.NODES))}
        points = [(0, 10, (0, 0, 0)), (58_000_000_000, 58_000_000_010, (1, 0, 1))]

        def inspect(rises=(), duplicate=None, skip=None, sample=text):
            report, records = {}, []
            stamps = [100, 200, 200, 300] + [10**9+i*10**7 for i in range(1, 6) if i != skip]
            if duplicate:
                stamps.append(10**9+duplicate*10**7+1)
            for i, stamp in enumerate(sorted(stamps)+[57_000_000_100]):
                records.extend([dict(type="info", count=i),
                                dict(type="clock", id=0, duration=480, rate="1/48000", nsec=stamp)])
                for name in hd.NODES:
                    value = sum(stamp >= 10**9+n*10**7 for n in rises)
                    records.append(dict(type="follower", name=name, id=graph[name][0], xrun_count=value))
            with self.assertRaises(hd.ProfileBreak):
                hd.finish(report, "folder", io.StringIO(json.dumps(records)), graph, points, None, sample, True, None)
            self.assertNotIn("cycles", report)
            self.assertIsNone(report["packets"]["microphone"]["gaps"][0]["xrun_delta"])
            return report["discontinuity"]["unaligned"]["local"]

        for rises, group in [((), "flat"), ((4, 5, 5), "two_rises"), ((3,), "other")]:
            local = inspect(rises)
            self.assertEqual(local["mix_frames"][group], 520)
            self.assertEqual(local["windows"]["microphone"], [dict(
                gap_delta=len(rises)-rises.count(5), returning=rises.count(4), following=rises.count(5))])
        for case in [dict(duplicate=1), dict(duplicate=3), dict(duplicate=4), dict(skip=2),
                     dict(sample=text.replace("driver 1440", "driver unknown"))]:
            with self.subTest(case=case):
                self.assertIsNone(inspect(**case)["windows"]["microphone"][0])
        local = inspect((4,), duplicate=5)
        self.assertEqual(local["windows"]["microphone"], [dict(gap_delta=1, returning=1, following=None)])
        self.assertEqual(local["mix_frames"]["unknown"], 520)

    @patch("full_hd_capture.verify_files", return_value=[])
    def test_local_driver_order_needs_independent_unique_closed_intervals(self, verify):
        text = self.packet_evidence().replace("poll: 0 unavailable", (
            "poll: 0 0 intervening, before final poll 99 ns, until dequeue 24999900 ns, "
            "intervening time 0 ns, first callback 24999800 ns, callback relative to cycle 299 to 301 ns, "
            "input after first 10 ns, CPU before callback 6 ns, "
            "SPA before/wait/after 5/24999786/9 ns, CPU 1/3/2 ns, poll request 10 ms"))
        graph = {name: (i, 100+i) for i, name in enumerate(("Dummy-Driver", *hd.NODES))}
        points = [(0, 10, (0, 0, 0)), (58_000_000_000, 58_000_000_010, (1, 0, 1))]

        text += ("\nMicrophone intervening polls measured for 520 of 520 single-input missing frames with "
                 "short runnable wait. Combined poll time reached one packet period in 0 of them."
                 "\nMicrophone time from event wait return to first audio callback reached one packet period for "
                 "0 of 520 single-input missing frames with short runnable wait. Thread CPU reached one period "
                 "for 0 of 0 measured in that subset."
                 "\nMicrophone final event wait measured for 520 of 520 single-input missing frames with "
                 "short runnable wait. Longest at gap 0 lasted 24999786 ns, thread CPU 3 ns.")

        def inspect(*, duplicate=6, sample=text, **change):
            report, records = {}, []
            stamps = [10**9+i*10**7 for i in sorted([*range(8), duplicate])] + [57_000_000_100]
            for i, stamp in enumerate(stamps):
                driver = dict(type="driver", id=0, signal=stamp+130, status="finished")
                if stamp == 1_040_000_000:
                    driver.update(change)
                records.extend([dict(type="info", count=i),
                                dict(type="clock", id=0, duration=480, rate="1/48000", nsec=stamp), driver])
                for name in hd.NODES:
                    records.append(dict(type="follower", name=name, id=graph[name][0], xrun_count=0))
            with self.assertRaises(hd.ProfileBreak):
                hd.finish(report, "folder", io.StringIO(json.dumps(records)), graph, points, None, sample, True, None)
            self.assertNotIn("cycles", report)
            self.assertIsNone(report["packets"]["microphone"]["gaps"][0]["xrun_delta"])
            return report["discontinuity"]["unaligned"]["local"]["windows"]["microphone"][0]

        self.assertEqual(inspect()["driver_order"], dict(scheduled_ns=0, prior_driver_ns=-9999870,
                                                          return_driver_ns=130, exit_ns=[290, 292],
                                                          dequeue_ns=[399, 401]))
        for option in (dict(duplicate=5), dict(signal=1_039_999_999), dict(signal=1_050_000_000),
                       dict(id=1), dict(status="triggered"), dict(signal=True), dict(sample=self.packet_evidence())):
            with self.subTest(option=option):
                self.assertNotIn("driver_order", inspect(**option))
        self.assertIsNone(inspect(duplicate=3))

    def test_local_mixer_union_requires_both_tracks_and_one_owner_per_transition(self):
        from full_hd_cycles import local_returns
        from test_full_hd_cycles import LOG
        text = LOG.replace("2000/2000 aligned frames, missing 0", "1960/2000 aligned frames, missing 40")
        text = text.replace("Both inputs missing: 0", "Both inputs missing: 40").replace(
            "system mix losses: 0 spans", "system mix losses: 1 spans\nsystem mix loss: 500 for 40 frames, unseen")
        records = []
        for i in (0, 1, 2, 3, 4, 5, 6, 6, 7):
            records.extend([dict(type="info"), dict(type="clock", id=0, duration=480, nsec=10**9+i*10**7)])
            for j, name in enumerate(hd.NODES):
                records.append(dict(type="follower", name=name, id=j+1, xrun_count=0))
        gap = dict(start=100, frames=960, prior_frames=480, driver_step=1440)
        packets = {name: dict(gaps=[gap.copy()]) for name in ("system", "microphone")}
        bound = dict(minimum=0, maximum=0, observations=[1, 1])
        bounds = {name: [bound] for name in packets}
        pairs = {name: [(48480, 49920)] for name in packets}

        def read():
            return local_returns(text, records, 10**9, 2*10**9, pairs, packets, bounds)

        self.assertEqual(read()["mix_frames"], dict(flat=520, other=0, unknown=0, two_rises=0))
        pairs["system"].append((49920, 53000))
        packets["system"]["gaps"].append(dict(gap, start=1400))
        bounds["system"].append(None)
        self.assertEqual(read()["mix_frames"], dict(flat=480, other=0, unknown=40, two_rises=0))
        pairs["system"][1] = (49000, 53000)
        self.assertIsNone(read()["windows"]["system"][0])

    @patch("full_hd_capture.observe", return_value=dict(cycles=30))
    @patch("full_hd_capture.verify_files")
    def test_valid_profile_with_good_and_bad_decodes(self, verify, observe):
        for broken in (False, True):
            report = {}
            verify.side_effect = ValueError("bad MP4") if broken else None
            args = (report, "folder", io.StringIO("[]"), {}, [None, None], 256, "", False, None)
            if broken:
                with self.assertRaisesRegex(ValueError, "bad MP4"):
                    hd.finish(*args)
            else:
                hd.finish(*args)
            self.assertEqual(report["stage"], "decoding" if broken else "complete")
            self.assertEqual(report["worker"], observe.return_value)
            self.assertNotIn("discontinuity", report)

    @patch("full_hd_capture.observe", return_value=dict(cycles=30))
    def test_labelled_packets_survive_bad_files_and_checks_remain_independent(self, observe):
        for bad_packet in (False, True):
            report = dict(labelled_switch=True, packets={"system": {}}, rejections={})

            def retain(row, tracks, text):
                self.assertIs(tracks, report["packets"])
                if bad_packet:
                    raise ValueError("bad labels")
                row["pre_gain_labels"] = dict(totals={"missing": 13})

            with (patch("full_hd_capture.retain_labelled_packets", side_effect=retain),
                  patch("full_hd_capture.verify_files", return_value=[]) as files):
                if not bad_packet:
                    files.side_effect = ValueError("bad MP4")
                with self.assertRaisesRegex(ValueError, "bad labels" if bad_packet else "bad MP4"):
                    hd.finish(report, "folder", io.StringIO("[]"), {}, [None, None], 128, "", False, None,
                              decode_audio_gaps=True)
                files.assert_called_once()
            if bad_packet:
                self.assertEqual(report["stage"], "labelled packets")
                self.assertNotIn("packet_stage", report)
                self.assertEqual(report["files"], [])
            else:
                self.assertEqual(report["stage"], "decoding")
                self.assertNotIn("files", report)
                self.assertEqual(report["packet_stage"], "profile")
                self.assertEqual(report["pre_gain_labels"]["totals"]["missing"], 13)

    def test_decode_failure_retains_original_parse_error(self):
        report = {}
        with patch("full_hd_capture.verify_files", side_effect=ValueError("bad MP4")):
            with self.assertRaisesRegex(ValueError, "bad MP4") as raised:
                hd.finish(report, "folder", io.StringIO("["), {}, [], 128, "", False, None)
        self.assertIsInstance(raised.exception.__context__, json.JSONDecodeError)
        self.assertEqual(report, dict(stage="decoding"))
