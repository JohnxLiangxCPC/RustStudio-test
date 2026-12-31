import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from native_external_load import Competition, plans
from pipewire_retry_recording import trial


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
