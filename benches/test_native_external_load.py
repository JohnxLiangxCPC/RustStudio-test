import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from native_external_load import Competition, plans, restart_report
from pipewire_retry_recording import trial
from rotation_timing import cut_frame, file_sync_timings


def recording():
    history = {}
    for n in range(4):
        cuts = [dict(file=i, start=start, frames=frames, first_peak=1/(n+1), rest_peak=0)
                for i, start, frames in ((2, 46528, 48128), (3, 94656, 1344))]
        history[n] = dict(cuts=cuts, weak_positions=[])
    return dict(segments=3, windows=200, weak_positions=[], history=history)


class FileSync(unittest.TestCase):
    active = "MP4 sync during encoding: segments 1, total 0.732 ms, peak 0.732 ms on segment 1"
    drain = "MP4 sync during drain: segments 2, total 207.400 ms, peak 206.608 ms on segment 2"
    final = dict(segment=2, sync_ms=206.608, total_ms=207.65)

    def test_delayed_packets_can_finish_more_than_one_file(self):
        text = self.active + "\n" + self.drain
        data = file_sync_timings(text, 3, self.final, rotation=dict(segment=1, sync_ns=732499))
        self.assertEqual(data["drain"]["total_us"], 207400)
        self.assertEqual(data["encoding"]["peak_us"], 732)
        for invalid in (text.replace("207.400", "206.607"), text.replace("206.608", "206.609"),
                        text.replace("segment 2", "segment 1"), text.replace("207.400", "500.000"),
                        text + "\n" + self.active, self.drain + "\n" + self.active):
            with self.assertRaises(ValueError):
                file_sync_timings(invalid, 3, self.final)
        with self.assertRaisesRegex(ValueError, "rotation"):
            file_sync_timings(text, 3, self.final, rotation=dict(segment=1, sync_ns=731499))

    def test_thread_costs_follow_the_exact_peak(self):
        active = "MP4 sync thread encoding: segment 1, sync 732001 ns, window 740000 ns, CPU 12000 ns, runnable wait 0 ns"
        drain = "MP4 sync thread drain: segment 2, sync 206608000 ns, window 206615000 ns, CPU unavailable, runnable wait 10 ns"
        text = "\n".join((self.active, active, self.drain, drain))
        data = file_sync_timings(text, 3, self.final)
        self.assertEqual(data["encoding"]["thread"]["unexplained_ns"], 720001)
        self.assertIsNone(data["drain"]["thread"]["unexplained_ns"])
        for bad in (text.replace("740000", "731000"), text.replace("732001", "732501"),
                    text.replace("encoding: segment 1,", "encoding: segment 2,"),
                    text.replace("CPU unavailable", "CPU -1 ns"), text.replace(active, ""), text + "\n" + drain):
            with self.assertRaises(ValueError):
                file_sync_timings(bad, 3, self.final)
        with self.assertRaisesRegex(ValueError, "thread"):
            file_sync_timings(text, 3, self.final, rotation=dict(segment=1, sync_ns=732000))

    def test_no_invented_empty_phase_on_success_or_failure(self):
        final = dict(segment=1, sync_ms=.732, total_ms=2)
        self.assertEqual(list(file_sync_timings(self.active.replace("encoding", "drain"), 1, final)), ["drain"])
        self.assertEqual(list(file_sync_timings(self.active, 1, final, complete=False)), ["encoding"])
        with self.assertRaisesRegex(ValueError, "coverage"):
            file_sync_timings(self.active, 1, final)
        with self.assertRaises(ValueError):
            file_sync_timings("", 1, final, complete=False)


class RotationFrame(unittest.TestCase):
    trace = ("MP4 rotation peak: segment 1 on frame 30 from 100 to 194000100 ns, "
             "trailer 100000 ns, sync 189000000 ns, publication 100000 ns\n"
             "MP4 cut frame 30: queue 20000 ns, video 3400000 ns, audio 300000 ns, "
             "output 189300000 ns, next queue 159000000 ns")

    def setUp(self):
        self.worker = dict(frames=60, slowest_index=30, slowest_ms=193, video_ms=3.4,
                           audio_ms=.3, mux_ms=189.3, max_queue_ms=159,
                           residence=dict(index=30, queue_ms=.02, work_ms=193, peak_ms=193.02,
                                          stages_ms=dict(video=3.4, audio=.3, output=189.3)),
                           finalization=dict(segment=1, trailer_ms=.1, sync_ms=189,
                                             publication_ms=.1, total_ms=189.2))

    def test_retains_same_frame_and_separate_successor(self):
        result = cut_frame(self.trace, self.worker)
        self.assertEqual(result["other_output_ns"], 100000)
        self.assertEqual(result["residence_ns"], 193020000)
        self.assertEqual(result["next_queue_ns"], 159000000)
        self.assertNotIn("start", result)

    def test_distinct_peaks_and_last_frame(self):
        self.worker.update(slowest_index=2, slowest_ms=195, mux_ms=.2,
                           finalization=dict(segment=3, total_ms=200))
        self.worker["residence"] = dict(index=31, peak_ms=210, queue_ms=159)
        self.assertEqual(cut_frame(self.trace, self.worker)["frame"], 30)
        self.worker["frames"] = 31
        self.worker["residence"]["index"] = 2
        report = cut_frame(self.trace.replace("159000000 ns", "unavailable"), self.worker)
        self.assertIsNone(report["next_queue_ns"])

    def test_reject_unmatched_stages_or_queue(self):
        for old, new in (("frame 30:", "frame 31:"), ("189300000", "189199999"),
                         ("159000000 ns", "unavailable"), ("159000000", "159000501"),
                         ("3400000", "3399499"), ("queue 20000", "queue 19000")):
            with self.subTest(old=old), self.assertRaises(ValueError):
                cut_frame(self.trace.replace(old, new), self.worker)
        with self.assertRaises(ValueError):
            cut_frame(self.trace + "\n" + self.trace, self.worker)


class RestartEvidence(unittest.TestCase):
    def test_merge_each_weak_position_without_dropping_late_changes(self):
        take = recording()
        window = dict(start=46560, restart_frames=480, shared_frames=0,
                      independent=["system_left"], continuous=[])
        take["weak_positions"].append(window)
        take["history"][0]["weak_positions"].append(window)
        take["history"][2]["weak_positions"].append(dict(window, start=47040, independent=["system_right"]))
        report = restart_report(take)
        self.assertEqual(report["cut_starts"], [46528, 94656])
        self.assertEqual(report["peak_errors"][3][1], [.25, 0])
        first, later = report["weak_windows"]
        self.assertEqual(first["replay"], [["system_left"], [], [], []])
        self.assertEqual(later["replay"], [[], [], ["system_right"], []])

    def test_reject_misaligned_and_missing_replays(self):
        take = recording()
        take["history"][3]["cuts"][0]["start"] += 1
        with self.assertRaisesRegex(ValueError, "shifted"):
            restart_report(take)
        del take["history"][3]
        with self.assertRaisesRegex(ValueError, "incomplete"):
            restart_report(take)
        take = recording()
        take["history"][2]["weak_positions"].append(dict(
            start=480, restart_frames=0, shared_frames=5, continuous=["microphone_left"], independent=[]))
        with self.assertRaisesRegex(ValueError, "missing continuous"):
            restart_report(take)


class StartupVisibility(unittest.TestCase):
    def profile(self, stamps, first=(4, 5), *, skip=None, hide=(), period=256):
        from probe_drivers import DRIVERS, NODES

        graph = {n: (i, 100+i) for i, n in enumerate(DRIVERS + NODES)}
        records = []
        for i, stamp in enumerate(stamps):
            records.extend([dict(type="info", count=30+i+(i == skip)),
                            dict(type="clock", id=0, nsec=stamp, rate="1/48000", duration=period),
                            dict(type="driver", id=0)])
            for j, node in enumerate(NODES):
                if i >= first[j] and i not in hide:
                    records.append(dict(type="follower", name=node, id=graph[node][0], xrun_count=i))
        return Competition.profile_start(records, graph, stamps[0], stamps[-1])

    def test_keep_adjacent_initial_repeats_and_first_single_input_reading(self):
        for first in ((4, 5), (5, 4)):
            stamp, prefix = self.profile([10, 20, 20, 20, 30, 40, 50], first)
            self.assertEqual(stamp, 30)
            self.assertEqual(prefix, dict(cycles=4, repeated=[2, 3], start_offset_ns=20,
                                          first_input_cycles=list(first)))
        self.assertEqual(self.profile([1, 2, 3], (0, 1))[1]["cycles"], 0)

    def test_repeat_preserves_rejection_phase_and_both_counter_endpoints(self):
        import io
        from unittest.mock import Mock, patch
        from native_external_load import AmbiguousDriverRepeat
        from rotation_timing import UnexpectedQueueTimeout
        from timeout_profile import attach_profile

        profiler = Mock()
        profiler.wait.return_value = 0
        cases = [
            ([1, 2, 2, 3, 4, 5, 6], (4, 5), (), 2, "startup", 2, None),
            ([1, 2, 3, 4, 4, 5, 6], (4, 5), (), None, "join", 1, None),
            ([1, 2, 3, 4, 4, 5, 6], (0, 1), (3, 4), None, "capture", 1, None),
            ([1, 2, 3, 4, 4, 5, 6], (0, 1), (), None, "capture", 1, 1),
        ]
        for stamps, first, hide, skip, phase, delta, rise in cases:
            with self.assertRaises(AmbiguousDriverRepeat) as repeated:
                self.profile(stamps, first, skip=skip, hide=hide)
            with patch("timeout_profile.deadline_profile", side_effect=repeated.exception), \
                    self.assertRaises(UnexpectedQueueTimeout) as failed:
                attach_profile(dict(pictures=74, timeout={}), profiler, io.StringIO("[]"), {}, 0, "", [], [])
            prefix = failed.exception.prefix
            self.assertEqual(prefix["profile_error"], "ambiguous_driver_repeat")
            self.assertNotIn("profile", prefix)
            detail = prefix["driver_repeat"]
            self.assertEqual((detail["phase"], detail["sequence_delta"]), (phase, delta))
            self.assertEqual(detail["first_input_cycles"], list(first))
            for state in detail["followers"].values():
                self.assertEqual(state["xruns"], rise)
            if phase == "join":
                self.assertEqual(detail["followers"]["system"], dict(previous=False, current=True, xruns=None))

    def test_reject_repeats_on_join_later_holes_and_invalid_prefixes(self):
        with self.assertRaisesRegex(ValueError, "ambiguous driver repeat"):
            self.profile([1, 2, 3, 4, 4, 5, 6])
        with self.assertRaisesRegex(ValueError, "ambiguous driver repeat"):
            self.profile([1, 2, 3, 4, 4, 5, 6], (0, 0), hide=(3, 4))
        with self.assertRaisesRegex(ValueError, "sequence gap"):
            self.profile([1, 2, 2, 3, 4, 5, 6], skip=2)
        with self.assertRaisesRegex(ValueError, "backward"):
            self.profile([1, 3, 2, 3, 4, 5, 6])
        with self.assertRaisesRegex(ValueError, "period"):
            self.profile([1, 2, 3, 4, 5, 6, 7], period=512)


class NativeLoad(unittest.TestCase):
    def test_reverse_all_three_conditions_at_each_frame_rate(self):
        rows = list(plans())
        self.assertEqual(len(rows), 12)
        for fps in (30, 60):
            group = [r for r in rows if r["fps"] == fps]
            order = [r["external_nice"] for r in group]
            self.assertEqual(set(order[:3]), {None, 0, 10})
            self.assertEqual(order[:3], order[3:][::-1])
            self.assertEqual({(r["nice"], r["worker_nice"], r["period"]) for r in group}, {(0, 0, 256)})

    def test_reject_incompatible_overrides_before_launch(self):
        for target in (True, 5, 19, -1):
            with self.assertRaisesRegex(ValueError, "invalid external"):
                Competition(None, target)
        for priority in (None, (5, 256), (0, 512)):
            with self.assertRaisesRegex(ValueError, "continuous 256"):
                trial(None, None, 30, {}, external=object(), native_priority=priority)

    def test_require_two_observations_on_the_same_unpinned_workers(self):
        fake = SimpleNamespace(encoder=None, allowed={0, 1})
        server = SimpleNamespace(pid=42, poll=lambda: None)
        task = Path("/proc/12/task/13/schedstat")
        with patch("native_external_load.Load", return_value=fake), \
                patch("native_external_load.worker", return_value=(Path("/proc/42/task/43"), 7)) as worker, \
                patch("os.sched_getaffinity", return_value={0, 1}) as mask:
            sample = Competition(None, None)
            sample.checkpoint(task, server)
            with self.assertRaisesRegex(ValueError, "two"):
                sample.finish()
            mask.return_value = {0}
            with self.assertRaisesRegex(ValueError, "placement"):
                sample.checkpoint(task, server)
            mask.return_value = {0, 1}
            worker.return_value = Path("/proc/42/task/43"), 8
            with self.assertRaisesRegex(ValueError, "worker"):
                sample.checkpoint(task, server)
            worker.return_value = Path("/proc/42/task/43"), 7
            sample.checkpoint(task, server)
            self.assertEqual(sample.finish(), dict(allowed_cpus=2, frames=0))
