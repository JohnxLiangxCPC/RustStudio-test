"""Deterministic tests for process-tree accounting and the OS counter layouts."""
import ctypes as c
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import macos_idle
import native_idle
import windows_idle


class NativeIdleTests(unittest.TestCase):
    def test_windows_uses_private_working_set_and_skips_stale_parent_pid(self):
        self.assertEqual(windows_idle.Process.pid.offset, 80)
        self.assertEqual(windows_idle.Process.private_ws.offset, 8)

        def process(pid, parent, start, usage, memory):
            return windows_idle.Process(pid=pid, parent=parent, created=start, user=usage,
                                        kernel=2, private_ws=memory)

        with patch.object(windows_idle, "processes", return_value=[
                process(9, 8, 12, 3, 201), process(8, 4, 11, 1, 99),
                process(6, 4, 7, 15, 4000), process(4, 1, 10, 10, 200)]):
            self.assertEqual(windows_idle.snapshot(4),
                             {4: (10, 1200, 200), 8: (11, 300, 99), 9: (12, 500, 201)})
            with self.assertRaisesRegex(RuntimeError, "exited"):
                windows_idle.snapshot(11)

    def test_macos_uses_footprint_and_converts_absolute_time(self):
        self.assertEqual(c.sizeof(macos_idle.Usage), 96)
        self.assertEqual(macos_idle.Usage.footprint.offset, 72)

        def usage(pid, flavor, buffer):
            self.assertEqual(flavor, 0)
            row = c.cast(buffer, c.POINTER(macos_idle.Usage)).contents
            row.user, row.system, row.started = 3, 6, pid + 1
            row.resident, row.footprint = 9000, pid * 10
            return 0

        def children(pid, buffer, size):
            self.assertEqual(size, c.sizeof(buffer))
            if pid == 7:
                buffer[0] = 8
                return 1
            return 0

        lib = SimpleNamespace(proc_pid_rusage=usage, proc_listchildpids=children)
        with patch.object(macos_idle.c, "CDLL", return_value=lib), \
                patch.object(macos_idle, "timebase", return_value=(125, 3)):
            self.assertEqual(macos_idle.snapshot(7), {7: (8, 375, 70), 8: (9, 375, 80)})
            lib.proc_listchildpids = lambda *_: 1024
            with self.assertRaisesRegex(RuntimeError, "incomplete"):
                macos_idle.snapshot(7)

    def test_tree_changes_reuse_regression_and_missing_memory_abort(self):
        baseline = {1: (7, 5, 32)}
        for after in [{}, {1: (8, 6, 33)}, {1: (7, 4, 33)}, {1: (7, 6, 0)},
                      {**baseline, 2: (8, 1, 5)}]:
            with self.subTest(after=after), self.assertRaises(RuntimeError):
                native_idle.totals(baseline, after)

    def test_nearest_rank_is_not_interpolated_and_cpu_is_host_normalized(self):
        stats = native_idle.statistics(3_000_000, 100_000_000, 4, list(range(300, 0, -1)))
        self.assertEqual(stats, dict(cpu_host_percent=0.75, memory_p95_bytes=285, memory_peak_bytes=300))
        for values in [(1, 1, 1, []), (1, 1, 1, [0]), (-1, 2, 2, [1]), (1, 0, 2, [1]), (1, 2, 0, [1])]:
            with self.assertRaises(ValueError):
                native_idle.statistics(*values)

    def setUp(self):
        self.clock = 0
        self.counters = Mock()
        self.counters.window.return_value = (900, 600)
        self.counters.snapshot.return_value = {4: (1, 2, 3)}
        for mock in [patch.object(native_idle, "platform_counters", return_value=(self.counters, "metric")),
                     patch.object(native_idle.os, "cpu_count", return_value=4),
                     patch.object(native_idle.time, "monotonic_ns", side_effect=lambda: self.clock),
                     patch.object(native_idle.time, "sleep", side_effect=self.sleep)]:
            mock.start()
            self.addCleanup(mock.stop)

    def sleep(self, seconds):
        self.clock += round(seconds * 1e9)

    def test_warmup_and_sampling_cost_do_not_accumulate_into_interval_drift(self):
        def sample(pid):
            self.sleep(0.01)
            return {pid: (4, self.clock // 10, self.clock // 1_000_000), 7: (5, self.clock // 5, 1024)}

        self.counters.snapshot.side_effect = sample
        row = native_idle.measure(4, warmup=60, seconds=3)
        self.assertEqual(row["processes"], 2)
        self.assertEqual(row["cpu_host_percent"], 7.5)
        self.assertEqual(row["elapsed_ns"], 3_010_000_000)
        self.assertEqual(row["samples_bytes"], [62054, 63054, 64054])
        self.assertEqual(self.counters.window.call_count, 5)

    def test_detect_slow_sampling_and_window_changes(self):
        self.counters.window.side_effect = [(800, 600), (800, 600), None]
        with self.assertRaisesRegex(RuntimeError, "window"):
            native_idle.measure(4, 0, 1)
        self.counters.window.side_effect = None
        self.counters.snapshot.side_effect = lambda _: self.sleep(1.1) or {4: (1, 0, 30)}
        with self.assertRaisesRegex(RuntimeError, "deadline"):
            native_idle.measure(4, 0, 1)

    def test_invalid_target_or_duration_does_not_start(self):
        for args in [(0, 0, 1), (-1, 1, 2), (1, -1, 2), (1, 0, 0)]:
            with self.assertRaises(ValueError):
                native_idle.measure(*args)
        self.counters.snapshot.assert_not_called()


if __name__ == "__main__":
    unittest.main()
