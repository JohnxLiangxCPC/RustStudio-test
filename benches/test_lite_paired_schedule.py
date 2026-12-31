import unittest
from unittest.mock import Mock, patch

from lite_paired_schedule import Timeline, observe
from lite_steady import run


def readings():
    return [(i*10, i*10+2, (i, 3_000_000 if i >= 4 else 0, i),
             (i*2, 3_000_000 if i >= 2 else 0, i)) for i in range(9)]


class PairedSchedule(unittest.TestCase):
    def test_short_wait_is_opt_in_and_sampler_cpu_is_separate(self):
        from pathlib import Path
        daemon = Mock(pid=99)
        daemon.poll.return_value = None
        for invalid in (None, True, 100., 0, 99, 101, 1001):
            with self.assertRaisesRegex(ValueError, "sample delay"):
                with observe(daemon, None, None, delay_us=invalid):
                    self.fail("invalid delay accepted")

        def collect(server, capture, stop, ready, delay_us):
            self.assertEqual(delay_us, 100)
            ready.set()
            stop.wait(1)
            return readings(), 1234

        with patch("daemon_schedule.worker", return_value=(Path("/proc/99/task/100"), 7)), \
                patch("lite_paired_schedule.os.sched_getaffinity", return_value={1, 2}), \
                patch("lite_paired_schedule._observe", side_effect=collect):
            with observe(daemon, None, None, delay_us=100) as result:
                self.assertNotIn("timeline", result)
            self.assertEqual(result["sampler"], dict(delay_us=100, cpu_ns=1234))
            self.assertEqual(result["timeline"].rows, readings())

    def test_fixed_wait_bands_include_only_complete_load_pairs(self):
        # One nanosecond on either side of each fractional period.
        waits = [90_000_000, 0, 2_666_666, 2_666_667, 5_333_333, 5_333_334,
                 10_666_666, 10_666_667, 100_000_000]
        rows = [(0, 2, (0, 0, 0), (0, 0, 0))]
        for i, wait in enumerate(waits, 1):
            rows.append((i*10, i*10+2, (i, rows[-1][2][1]+wait, i), (i, i*3, i)))
        result = Timeline(rows).load_sample((1, 91))
        server = result["wait_bins"]["server"]
        self.assertEqual(server["counts"], [1, 1, 2, 2, 1])
        self.assertEqual(server["ns"], [0, 2_666_666, 8_000_000, 16_000_000, 10_666_667])
        self.assertEqual(server["peak_ns"], 10_666_667)
        self.assertEqual(result["wait_bins"]["capture"]["counts"], [0, 7, 0, 0, 0])
        for name, bins in result["wait_bins"].items():
            self.assertEqual(sum(bins["ns"]), result[name][1])
            self.assertEqual(sum(bins["counts"]), result["intervals"])

    def test_midpoint_period_is_limited_to_paired_observation(self):
        from pathlib import Path

        with patch("pipewire_retry_recording.trial") as trial:
            options = dict(trace=True, pressure=6, second_driver="microphone", second_period=256,
                           tones=True, wide=True, sustained=True, encoder_nice=0,
                           inherited_load="active", server_hold=False)
            with self.assertRaises(ValueError):
                run(Path("."), Path("."), 512, **options)
            row = run(Path("."), Path("."), 512, **options, paired="shared")
            trial.assert_called_once()
            self.assertEqual(row["second_period"], 256)

    def test_reverse_sparse_cpus_without_publishing_ids(self):
        from lite_paired_schedule import placement

        allowed = {43, 17, 81}
        for i, cpu in enumerate((17, 43)):
            self.assertEqual(placement("inherited", cpu, allowed), (None, dict(encoder=i, server=None)))
            self.assertEqual(placement("shared", cpu, allowed), (cpu, dict(encoder=i, server=i)))
            self.assertEqual(placement("separate", cpu, allowed),
                             ((43, 17)[i], dict(encoder=i, server=1-i)))
        for cpu, mask in [(17, {17}), (81, allowed), (1, allowed)]:
            with self.assertRaises(ValueError):
                placement("separate", cpu, mask)

    def test_load_counts_require_all_repeated_candidates_inside(self):
        timeline = Timeline(readings())
        self.assertEqual(timeline.load_sample((11, 63))["span_ns"], [38, 42])
        with self.assertRaises(ValueError):
            timeline.load_sample((21, 30))
        clock = dict(relative_ns=[-14, 29], core_ns=[-13, 28])
        source = dict(rows=[dict(frames=256, driver_clock=clock)])
        for interval in ((12, 63), (11, 62)):
            result = timeline.gaps(source, (25, 34), 128, interval)
            self.assertEqual(result["during"], {})
            self.assertEqual(result["counts"], {"overlap_long_unknown": 1})
        self.assertEqual(timeline.gaps(source, (25, 34), 128, (11, 63))["during"], {"long_unknown": 1})

    def test_brackets_exclude_crossing_reads_and_do_not_clip_charges(self):
        result = Timeline(readings()).bounds(11, 14, 62, 63)
        self.assertEqual(result["inner"], dict(span_ns=[38, 42], intervals=4,
                                                server=[4, 3_000_000, 4], capture=[8, 0, 4]))
        self.assertEqual(result["outer"]["capture"], [14, 3_000_000, 7])
        self.assertEqual(result["outer"]["span_ns"], [68, 72])

    def test_exact_boundaries_and_incomplete_coverage(self):
        timeline = Timeline(readings())
        self.assertEqual(timeline.bounds(12, 20, 32, 40)["inner"]["intervals"], 1)
        self.assertIsNone(timeline.bounds(22, 25, 39, 41)["inner"])
        self.assertIsNone(timeline.bounds(0, 4, 80, 81)["outer"])
        self.assertEqual(timeline.summary((10, 31))["samples"], 9)
        with self.assertRaises(ValueError):
            timeline.bounds(20, 19, 30, 40)

    def test_regression_in_either_thread_fails(self):
        for k in (2, 3):
            rows = readings()
            last = list(rows[-1])
            last[k] = (1, 0, 0)
            rows[-1] = tuple(last)
            with self.assertRaises(ValueError):
                Timeline(rows)
        with self.assertRaises(ValueError):
            Timeline(readings()[:2]*2)

    def test_control_overlap_repeated_bounds_and_compact_tail(self):
        def edge(a, b):
            return dict(frames=256, driver_clock=dict(relative_ns=[a, b], core_ns=[a+1, b-1]))
        source = dict(rows=[{}, edge(-14, 29)], tone_tail=dict(rows=[edge(31, 33)]*6))
        result = Timeline(readings()).gaps(source, (25, 34), 128)
        self.assertEqual(result["counts"], {"overlap_long_unknown": 1, "after_short_short": 6})
        self.assertEqual(result["examples"][0]["index"], 1)
        self.assertEqual(result["omitted"], 1)

    def test_restores_only_the_test_worker_after_failure(self):
        from pathlib import Path
        daemon = Mock(pid=99)
        daemon.poll.return_value = None
        def observe_until_stop(server, capture, stop, ready, delay_us):
            self.assertEqual(delay_us, 1000)
            ready.set()
            stop.wait(1)
        with patch("daemon_schedule.worker", return_value=(Path("/proc/99/task/100"), 7)), \
                patch("lite_paired_schedule.os.sched_getaffinity", return_value={1, 2}), \
                patch("lite_paired_schedule.os.sched_setaffinity") as place, \
                patch("lite_paired_schedule._observe", side_effect=observe_until_stop):
            with self.assertRaisesRegex(RuntimeError, "trial"):
                with observe(daemon, None, 2):
                    raise RuntimeError("trial")
            self.assertEqual([c.args for c in place.call_args_list], [(100, {2}), (100, {1, 2})])

    def test_encoder_priority_control_preserves_unpinned_capture(self):
        from pathlib import Path

        args = dict(pressure=3, trace=True, tones=True, second_driver="microphone",
                    second_period=256, wide=True, sustained=True, encoder_nice=10,
                    inherited_load="active", paired="shared", server_hold=False)
        with patch("pipewire_retry_recording.trial") as trial:
            row = run(Path("."), Path("."), 512, **args)
            trial.assert_called_once()
            self.assertEqual((row["encoder_nice"], row["worker_nice"]), (10, 0))
            self.assertFalse(row["pause_encoder"])
            trial.reset_mock()
            separate = run(Path("."), Path("."), 512, **dict(args, paired="separate"))
            self.assertEqual(separate["paired"], "separate")
            self.assertEqual((separate["encoder_nice"], separate["worker_nice"]), (10, 0))
            for change in (dict(paired="inherited"), dict(paired=None),
                           dict(encoder_nice=19), dict(inherited_load="idle"), dict(pressure=4)):
                with self.assertRaises(ValueError):
                    run(Path("."), Path("."), 512, **dict(args, **change))
            trial.assert_called_once()

    def test_pairing_requires_a_controlled_trial(self):
        for mode in ("inherited", "shared", "other"):
            with self.assertRaises(ValueError):
                run(None, None, 512, paired=mode)
