"""Exercise the media service comparison without querying unrelated host services."""
import json
import os
import subprocess
import sys
import time
import unittest
from unittest.mock import Mock, patch

from native_idle import measure_groups, platform_counters, snapshot_groups
from native_services import compare


class ServiceTests(unittest.TestCase):
    @staticmethod
    def sample(cpu, memory):
        return dict(logical_cpus=4, metric="physical_footprint",
                    cpu_host_percent=cpu, memory_p95_bytes=memory)

    def test_decreases_and_increases_are_separate_from_the_application(self):
        baseline = {62: self.sample(0.4, 450), 40: self.sample(0, 320)}
        active = {62: self.sample(0.1, 210), 40: self.sample(1, 640), 104: self.sample(4, 500)}
        calls = []

        def observe(group, warmup, seconds, **kwargs):
            calls.append((group, warmup, seconds, kwargs))
            return (active if kwargs else baseline), {pid: pid + 10 for pid in group}

        with patch("native_services.measure_groups", side_effect=observe):
            report = compare([62, 40], lambda: calls.append("started") or 104)
        self.assertEqual(calls, [([62, 40], 0, 60, {}), "started", ([104, 62, 40], 60, 300, {"visible": 104})])
        self.assertEqual(report["app"], active[104])
        first, second = report["services"]
        self.assertEqual((first["cpu_percentage_points"], first["memory_p95_delta_bytes"]), (-0.3, -240))
        self.assertEqual((second["cpu_percentage_points"], second["memory_p95_delta_bytes"]), (1, 320))
        self.assertNotIn("104", json.dumps(report))

    def test_service_restart_or_change_of_host_capacity_aborts(self):
        sample = self.sample(1, 12)
        for change, identity in [({}, 80), (dict(logical_cpus=8), 79), (dict(metric="other"), 79)]:
            phases = [({2: sample}, {2: 79}), ({2: dict(sample, **change), 8: sample}, {2: identity, 8: 10})]
            with patch("native_services.measure_groups", side_effect=phases), self.assertRaises(RuntimeError):
                compare([2], lambda: 8)

    def test_process_trees_must_be_disjoint(self):
        counters = Mock()
        counters.snapshot.side_effect = [{2: (), 3: ()}, {3: ()}]
        with self.assertRaisesRegex(RuntimeError, "overlapping"):
            snapshot_groups(counters, [2, 3])
        with patch("native_idle.platform_counters", return_value=(counters, "metric")):
            for roots in [[], [2, 2], [-1]]:
                with self.assertRaises(ValueError):
                    measure_groups(roots, 0, 1)

    @unittest.skipUnless(sys.platform in ("win32", "darwin"), "native host counters")
    def test_own_children_share_elapsed_time_and_cpu_unit(self):
        counters, _ = platform_counters()
        command = [sys.executable, "-B", "-c",
                   "import time,sys; b=bytearray(8*1024**2); b[::4096]=bytes([1])*2048; "
                   "print('ready',flush=True); sys.stdin.readline()"]
        processes = []
        try:
            for _ in range(2):
                child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
                processes.append(child)
                self.assertEqual(child.stdout.readline().strip(), b"ready")
            roots = [proc.pid for proc in processes]
            tree = counters.snapshot(os.getpid())
            self.assertTrue(set(roots).issubset(tree))
            with self.assertRaisesRegex(RuntimeError, "overlapping"):
                snapshot_groups(counters, [os.getpid(), roots[0]])
            samples, _ = measure_groups(roots, 0, 2)
            self.assertEqual(samples[roots[0]]["elapsed_ns"], samples[roots[1]]["elapsed_ns"])
            for row in samples.values():
                self.assertGreater(row["memory_p95_bytes"], 8 * 1024**2)
                self.assertEqual(len(row["samples_bytes"]), 2)
            original = counters.snapshot(os.getpid())[os.getpid()][1]
            start = time.process_time_ns()
            while time.process_time_ns() - start < 500_000_000:
                sum(range(10000))
            used = time.process_time_ns() - start
            observed = counters.snapshot(os.getpid())[os.getpid()][1] - original
            self.assertAlmostEqual(observed / used, 1.0, delta=0.15)
        finally:
            for child in processes:
                child.communicate(input=b"stop\\n", timeout=10)


if __name__ == "__main__":
    unittest.main()
