import os
import unittest
from unittest.mock import patch

from rotation_delay import DELAY_NS, STAGES, VARIABLE, check, plans, run


class RotationDelay(unittest.TestCase):
    def test_same_load_in_reverse_order(self):
        rows = list(plans())
        self.assertEqual(len(rows), 10)
        self.assertEqual([r["pause"] for r in rows[:5]], [None, *STAGES])
        self.assertEqual([r["pause"] for r in rows[:5]], [r["pause"] for r in rows[:4:-1]])
        self.assertEqual({(r["fps"], r["external_nice"]) for r in rows}, {(30, 0)})

    def test_requires_the_selected_stage_and_inclusive_floor(self):
        rotation = dict(segment=1, next_queue_ns=0, output_ns=DELAY_NS, trailer_ns=0,
                        sync_ns=DELAY_NS, publication_ns=0, other_output_ns=0)
        row = dict(pause="sync", rotation=rotation, over_budget=1, residence=dict(over_100_ms=2))
        check(row)
        for change in (dict(pause="publication"), dict(over_budget=0), dict(residence=dict(over_100_ms=0)),
                       dict(rotation=dict(rotation, trailer_ns=1)), dict(rotation=dict(rotation, segment=2)),
                       dict(rotation=dict(rotation, next_queue_ns=None)),
                       dict(rotation=dict(rotation, sync_ns=DELAY_NS-1, publication_ns=1))):
            with self.subTest(change=change), self.assertRaises(ValueError):
                check(dict(row, **change))

    def test_sync_delay_must_belong_to_the_right_file_and_phase(self):
        plans_by_sync = list(plans(sync_phases=True))
        self.assertEqual([p["pause"] for p in plans_by_sync],
                         [None, "sync1", "sync2", "sync3", "sync3", "sync2", "sync1", None])
        rotation = dict(segment=1, next_queue_ns=1, output_ns=1000, trailer_ns=0,
                        sync_ns=1000, publication_ns=0, other_output_ns=0)
        phases = dict(encoding=dict(segments=1, segment=1, peak_us=1),
                      drain=dict(segments=2, segment=2, peak_us=206608))
        row = dict(rotation=rotation, syncs=phases, pause="sync2", over_budget=0,
                   residence=dict(over_100_ms=0))
        check(row)
        with self.assertRaisesRegex(ValueError, "wrong sync"):
            check(dict(row, pause="sync3"))
        phases["drain"]["peak_us"] -= 1
        with self.assertRaisesRegex(ValueError, "duration"):
            check(row)
        phases["encoding"]["peak_us"] = 206608
        with self.assertRaisesRegex(ValueError, "in-frame"):
            check(dict(row, pause="sync1"))

    def test_sleep_and_spin_need_different_evidence(self):
        cases = list(plans(sync_thread=True))
        order = [None, "sync1", "cpu-sync1", "sync3", "cpu-sync3"]
        self.assertEqual([p["pause"] for p in cases], order + order[::-1])
        rotation = dict(segment=1, next_queue_ns=1, output_ns=1000, trailer_ns=0,
                        sync_ns=1000, publication_ns=0, other_output_ns=0)
        cost = dict(cpu_ns=0, unexplained_ns=206608000)
        phases = dict(encoding=dict(segments=1), drain=dict(segments=2, segment=3, peak_us=206608, thread=cost))
        row = dict(rotation=rotation, syncs=phases)
        check(dict(row, **cases[3]))
        with self.assertRaisesRegex(ValueError, "spin CPU"):
            check(dict(row, **cases[4]))
        cost.update(cpu_ns=200000000, unexplained_ns=6608000)
        check(dict(row, **cases[4]))
        with self.assertRaisesRegex(ValueError, "residual"):
            check(dict(row, **cases[3]))
        cost["unexplained_ns"] = None
        with self.assertRaisesRegex(ValueError, "missing sync counters"):
            check(dict(row, **cases[3]))

    def test_pressure_requires_the_blocked_slot_at_sixty_fps(self):
        from rotation_delay import pressure_plans
        cases = list(pressure_plans())
        self.assertEqual(len(cases), 8)
        rotation = dict(segment=1, frame=61, next_queue_ns=2, output_ns=260000000, trailer_ns=0,
                        sync_ns=260000000, publication_ns=0, other_output_ns=0)
        row = dict(rotation=rotation, queue_recovery=None, over_budget=1, residence=dict(over_100_ms=1))
        check(dict(row, **cases[0]))
        for retry in (None, dict(slot=73), dict(slot=75)):
            row["queue_recovery"] = retry
            with self.assertRaisesRegex(ValueError, "queue recovery"):
                check(dict(row, **cases[3]))
        row["queue_recovery"] = dict(slot=74)
        check(dict(row, **cases[3]))

    def test_queue_recovery_pairs_summary_and_poll_cost(self):
        from rotation_timing import queue_recovery
        summary = "Encoder queue recovered on 1 intervals, longest retry 10.000 ms"
        cost = "CPU 500 ns, runnable wait 0 ns"
        empty = "ready 0 to 0, gained 0, expired 0, invalidated 0"
        trace = ("Encoder retry phases: recovered slot 74, elapsed 10000000 ns, budget 99000000 ns, "
                 "2 waits, 1 polls, 1 signals, vacancy 9500000 ns, audio 499999 ns (lock 11, drain 30200), "
                 "system 2 packets 0 gaps, microphone 1 packets 0 gaps, crossed none\n"
                 f"Encoder retry thread: recovered slot 74, vacancy {cost}, audio {cost}\n"
                 f"Encoder retry unread: recovered slot 74, system {empty}, microphone {empty}\n")
        self.assertIsNone(queue_recovery("", 120))
        row = queue_recovery(trace + summary, 120)
        self.assertEqual((row["intervals"], row["slot"], row["polls"]), (1, 74, 1))
        for invalid in (summary, trace, trace + summary.replace("10.000", "9.999")):
            with self.assertRaises(ValueError):
                queue_recovery(invalid, 120)

    def test_fractional_final_window_excludes_lead_and_padding(self):
        import math
        from recording_content import LEAD_IN, SHORT
        from rotation_timing import audio_end

        def signal(frames, right=True):
            pcm = [0.0] * (LEAD_IN * 2)
            for n in range(frames):
                value = sum(0.15 * math.sin(2 * math.pi * hz * n / 48000) for hz in (440, 660))
                pcm.extend([value, value if right else 0.0])
            return pcm + [float("nan")] * (-len(pcm) % 2048)

        for tail in (0, 160, 320):
            frames = 2 * SHORT + tail
            pcm = signal(frames)
            end = audio_end(pcm, frames)
            self.assertEqual((end["start"], end["end"], end["remainder"]), (frames - SHORT, frames, tail))
            self.assertEqual(end["remainder_rms"] is None, tail == 0)
            with self.assertRaisesRegex(ValueError, "length"):
                audio_end(pcm[:-1], frames)
            with self.assertRaisesRegex(ValueError, "tone"):
                audio_end(signal(frames, right=False), frames)

        # The full window still has both tones when just the last 160 frames
        # of one channel vanish. Check that the residual cannot pass on energy
        # from the preceding block or the padded end of the last AAC packet.
        pcm = signal(1120)
        pcm[2*(LEAD_IN + 960)+1:2*(LEAD_IN + 1120):2] = [0.0] * 160
        with self.assertRaisesRegex(ValueError, "fractional"):
            audio_end(pcm, 1120)

    def test_timeout_can_overlap_a_nonpeak_sync_or_only_part_of_a_retry(self):
        from rotation_timing import sync_overlap
        phases = dict(encoding=dict(segments=2, segment=2, peak_us=401000))
        row = ("MP4 sync at queue timeout: segment 1, 54.000 ms elapsed of 100.000 ms, "
               "54.000 ms of retry overlapped")
        blocked = dict(elapsed_ns=99999450)
        self.assertIsNone(sync_overlap("", phases, blocked))
        self.assertEqual(sync_overlap(row, phases, blocked)["retry_overlap_us"], 54000)
        full = row.replace("54.000 ms elapsed", "100.000 ms elapsed").replace("54.000", "99.999")
        self.assertEqual(sync_overlap(full, phases, blocked)["retry_overlap_us"], 99999)
        for bad in ("", row + "\n" + row, row.replace("segment 1", "segment 2"),
                    row.replace("segment 1", "segment 3"), row.replace("100.000", "53.999"),
                    full.replace("99.999", "99.998")):
            with self.assertRaises(ValueError):
                sync_overlap(bad, phases, blocked, required=True)

    def test_queue_timeout_mix_excludes_the_rejected_frame_and_rounding(self):
        from rotation_timing import timeout_mix

        def report(end, mixed):
            return (f"Published mix (48000 Hz, end excluded): 0..{end} of {mixed} stereo frames, "
                    f"{mixed-end} after the published range")

        row = timeout_mix(report(68800, 70560), 30, 43, 43)
        self.assertEqual((row["end"], row["rejected_end"], row["carry_frames"]), (68800, 70400, 160))
        self.assertIsNone(row["reported_missing"])
        row = timeout_mix(report(59200, 60000), 60, 74, 74)
        self.assertEqual((row["tail_frames"], row["rejected_end"], row["carry_frames"]), (800, 60000, 0))
        for text in ("", report(59200, 59520), report(59200, 60480),
                     report(59200, 60000).replace("800 after", "799 after"),
                     report(60800, 61920), report(59200, 60000) + "\n" + report(59200, 60000)):
            with self.assertRaises(ValueError):
                timeout_mix(text, 60, 74, 74)
        with self.assertRaises(ValueError):
            timeout_mix(report(59200, 60000), 60, 74, 73)

    def test_timeout_tones_require_both_speakers_and_a_real_return(self):
        import math
        from recording_content import LEAD_IN, SHORT
        from rotation_timing import timeout_tones

        loss = dict(inputs=dict(microphone={}), longest=dict(start=SHORT, frames=4*SHORT, saved=4*SHORT))
        def check(*, end=5, right=True, windows=10):
            pcm = [0.0] * (2 * LEAD_IN)
            for n in range(windows*SHORT):
                value = .15 * math.sin(2 * math.pi * 660 * n / 48000)
                if not SHORT <= n < end*SHORT:
                    value += .15 * math.sin(2 * math.pi * 440 * n / 48000)
                pcm.extend([value, value if right else 0.0])
            return timeout_tones(pcm, windows*SHORT, [4, 3], loss, "microphone")

        self.assertEqual(check()["recovered"]["delay"]["both"], 0)
        bounds = dict(saved=dict(minimum=8), outside=dict(maximum=2))
        extra = dict(inputs=dict(system=bounds, microphone=bounds))
        with self.assertRaisesRegex(ValueError, "isolated microphone.*system.*10"):
            timeout_tones([], 0, [], extra, "microphone")
        with self.assertRaisesRegex(ValueError, "no reported loss"):
            timeout_tones([], 0, [], None, "system")
        for invalid in (dict(right=False), dict(end=1), dict(end=7), dict(windows=9)):
            with self.assertRaises(ValueError):
                check(**invalid)

    def test_timeout_loss_crosses_saved_end_then_rejection_and_carry(self):
        from rotation_timing import timeout_mix

        def report(start=68720, length=1800):
            ms = (length + 47) // 48
            saved = max(0, 68800-start)
            location = (f"Published gap range: 00002.mp4 frame {start+1600-49152} to "
                        "00002.mp4 frame 21248 (end excluded)\n" if saved else "")
            return ("Published mix (48000 Hz, end excluded): 0..68800 of 70560 stereo frames, "
                    "1760 after the published range\n"
                    "Interrupted mix (48 kHz, before volume). May include unsaved audio.\n"
                    f"Microphone missing {length} frames ({ms} ms), longest {ms} ms at 0:00:01.{start//48-1000:03}\n"
                    f"Microphone loss in frames: expired 0, holes {length}, underrun 0 (0 arrived late)\n"
                    f"Interrupted input coverage: 70560 mixed, 0 preroll, {length} incomplete, "
                    f"longest {length} from {start} at 48000 Hz\n"
                    f"Longest input gap (stereo frames): {saved} in published MP4s, {length-saved} outside\n"
                    f"{location}Microphone input loss (stereo frames): {saved} in published MP4s, "
                    f"{length-saved} outside")

        def read(text):
            return timeout_mix(text, 30, 43, 43, [48, 21])["loss"]

        loss = read(report())
        gap = loss["longest"]
        self.assertEqual((gap["saved"], gap["rejected"], gap["carry"]), (80, 1600, 120))
        self.assertEqual(loss["inputs"]["microphone"]["outside"], dict(minimum=1720, maximum=1720))
        self.assertEqual(read(report(70410, 100))["longest"]["files"], [])
        for bad in (report().replace("21248", "21249"), report().replace("80 in", "79 in"),
                    report().replace("80 in published MP4s, 1720 outside", "79 in published MP4s, 1721 outside"),
                    report().split("Microphone input loss")[0]):
            with self.assertRaises(ValueError):
                read(bad)

    def test_rejection_clock_must_match_slot_and_cover_the_retry(self):
        from rotation_timing import retry_clock
        blocked = dict(slot=74, elapsed_ns=101)
        line = "Encoder timeout clock: slot 74, rejected between 200 and 205 ns"
        self.assertEqual(retry_clock(line, blocked), (200, 205))
        self.assertEqual(retry_clock(line.replace("205", "200"), blocked), (200, 200))
        for wrong in ("", line + "\n" + line, line.replace("74", "73"), line.replace("200", "100"),
                      line.replace("205", "199"), line.replace("205", str(2**64)), line + " BAD"):
            with self.assertRaises(ValueError):
                retry_clock(wrong, blocked)

    def test_timeout_xruns_exclude_unresolved_edges_and_unknown_counters(self):
        from timeout_profile import counter_window
        readings = [(10, 0), (12, 1), (13, 2), (14, None), (15, 3), (16, 5)]
        result = counter_window(readings, 13, 15, 17)
        self.assertEqual((result["xruns"], result["before"], result["retry"], result["unassigned"]),
                         (5, 1, 2, 2))
        self.assertEqual((result["absent"], result["last_before_timeout_ns"]), (1, 1))
        self.assertIsNone(counter_window(readings[:5], 13, 15, 17)["retry"])
        self.assertIsNone(counter_window([(10, None)], 13, 15, 17)["xruns"])
        with self.assertRaisesRegex(ValueError, "decreasing"):
            counter_window(readings + [(17, 2)], 13, 15, 17)

    def test_profile_error_keeps_verified_media_and_fails_the_take(self):
        import io
        from unittest.mock import Mock
        from rotation_timing import UnexpectedQueueTimeout
        from timeout_profile import attach_profile

        profiler = Mock()
        profiler.wait.return_value = 0
        for data, code in (("[]", "ValueError"), ("?", "JSONDecodeError")):
            prefix = dict(timeout={}, pictures=74)
            with patch("timeout_profile.deadline_profile", side_effect=ValueError("ambiguous driver repeat at 99")), \
                    self.assertRaises(UnexpectedQueueTimeout) as error:
                attach_profile(prefix, profiler, io.StringIO(data), {}, 0, "sensitive", [], [])
            self.assertEqual(error.exception.prefix, dict(timeout={}, pictures=74, profile_error=code))

    def test_worker_retry_excludes_partial_reads_and_drain(self):
        from timeout_profile import retry_worker
        points = [(8, 11, (0, 0, 0)), (14, 15, (10, 20, 30)), (20, 22, (11, 20, 31)),
                  (28, 30, (13, 24, 31)), (31, 33, (25, 25, 35)), (41, 43, (30, 30, 37))]
        row = retry_worker(points, 10, 32)
        self.assertEqual(row["observations"], 3)
        self.assertEqual(row["sample"], dict(start_after_ns=5, end_before_ns=4, span_ns=13,
                         read_uncertainty_ns=3, largest_interval_ns=6, cpu_ns=3, runnable_wait_ns=4, slices=1))
        self.assertEqual(retry_worker(points, 11, 21), dict(observations=1, sample=None))
        self.assertIsNone(retry_worker([], 10, 32)["sample"])
        with self.assertRaisesRegex(ValueError, "invalid worker interval"):
            retry_worker(points[::-1], 10, 32)

    def test_timeout_profile_keeps_worker_window_and_drops_post_timeout_cycles(self):
        from probe_drivers import DRIVERS, NODES
        from timeout_profile import deadline_profile
        graph = {name: (i, 100+i) for i, name in enumerate(DRIVERS + NODES + ("test-output", "tone-mic"))}
        records = []
        for i in range(12):
            records.extend([dict(type="info", count=i+(i >= 6)), dict(type="clock", id=0,
                            nsec=10*i+10, duration=256, rate="1/48000"), dict(type="driver", id=0, xrun_count=i)])
            for name in NODES + ("tone-mic",):
                records.append(dict(type="follower", name=name, id=graph[name][0], xrun_count=i))
        text = "Encoder timeout clock: slot 43, rejected between 100 and 102 ns"
        row = deadline_profile(records, graph, 10, text, dict(slot=43, elapsed_ns=30),
                               [(20, 21, (1, 5, 2)), (40, 42, (4, 7, 3))])
        self.assertEqual((row["cycles"], row["missed_cycles"], row["retry_cycles"], row["uncertain_cycles"]),
                         (10, 1, 3, 1))
        self.assertEqual(row["counters"]["driver"]["xruns"], 9)
        self.assertEqual(row["counters"]["system"]["retry"], 2)
        self.assertIsNone(row["counters"]["monitor"]["xruns"])
        self.assertEqual((row["worker"][0]["runnable_wait_ns"], row["worker"][0]["end_before_ns"]), (2, 60))

    def test_timeout_needs_the_exact_drained_prefix(self):
        from rotation_delay import timeout_plans
        from rotation_timing import queue_timeout
        cases = list(timeout_plans())
        self.assertEqual([row["external_nice"] for row in cases], [None, 0, 0, None])
        with self.assertRaisesRegex(ValueError, "controlled queue"):
            check(cases[0])
        check(dict(cases[0], timeout=dict(slot=74)))
        text = ("encoder queue full at playout deadline\n"
                "Encoder retry timeout: slot 74 waited 100.012 ms, 12/12 frames pending, frame 61 active for 318.000 ms\n"
                "Recording stopped early. Saved all 74 submitted frames.\n"
                "Published video 720p60 segments=2 duration_ms=1266\n")
        for old, new in (("74 waited", "75 waited"), ("61 active", "62 active"),
                         ("74 submitted", "73 submitted"), ("1266", "1233"), ("segments=2", "segments=1")):
            with self.assertRaisesRegex(ValueError, "published video"):
                queue_timeout(text.replace(old, new), None, 60)
        with self.assertRaisesRegex(ValueError, "isolated timeout"):
            queue_timeout(text, None, 60)

    def test_queue_snapshot_allows_dequeue_but_rejects_a_different_slot(self):
        from rotation_timing import timeout_snapshot
        row = ("Encoder retry timeout: slot 43 waited 100.004 ms, 11/12 frames pending, "
               "frame 31 active for 2.120 ms")
        self.assertIsNone(timeout_snapshot("", 43))
        self.assertEqual(timeout_snapshot(row, 43)["active_frame"], 31)
        idle = row.split("frame 31")[0] + "active frame unavailable"
        self.assertIsNone(timeout_snapshot(idle, 43)["active_ms"])
        for invalid in (row.replace("slot 43", "slot 42"), row.replace("31 active", "30 active"),
                        idle.replace("11/12", "13/12"), row + "\n" + row):
            with self.assertRaises(ValueError):
                timeout_snapshot(invalid, 43)

    def test_saved_prefix_never_converts_an_unexpected_timeout_to_success(self):
        import json
        from rotation_delay import run_cases, UnexpectedQueueTimeout
        prefix = dict(pictures=43, segments=2)
        plans = [dict(number=1), dict(number=2)]
        with patch("rotation_delay.run", side_effect=[UnexpectedQueueTimeout(prefix), dict(stage="complete")]), \
                patch("builtins.print") as report:
            self.assertEqual(run_cases(None, None, plans), 1)
        failed, after = [json.loads(c.args[0]) for c in report.call_args_list]
        self.assertEqual(failed, dict(number=1, stage="failed", error="queue_timeout", prefix=prefix))
        self.assertEqual(after, dict(stage="complete"))

    def test_capture_failure_restores_control_environment(self):
        with patch.dict(os.environ, {}, clear=True), patch("rotation_delay.capture") as capture:
            def fail(*args):
                self.assertEqual(os.environ[VARIABLE], "trailer")
                raise RuntimeError("interrupted")
            capture.side_effect = fail
            with self.assertRaises(RuntimeError):
                run(None, None, dict(pause="trailer"))
            self.assertNotIn(VARIABLE, os.environ)
            os.environ[VARIABLE] = "sync"
            with self.assertRaisesRegex(ValueError, "inherited"):
                run(None, None, dict(pause=None))
            self.assertEqual(os.environ[VARIABLE], "sync")
