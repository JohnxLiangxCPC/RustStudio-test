import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from native_external_load import Competition, plans, restart_report
from pipewire_retry_recording import trial


def recording():
    history = {}
    for n in range(4):
        cuts = [dict(file=i, start=start, frames=frames, first_peak=1/(n+1), rest_peak=0)
                for i, start, frames in ((2, 46528, 48128), (3, 94656, 1344))]
        history[n] = dict(cuts=cuts, weak_positions=[])
    return dict(segments=3, windows=200, weak_positions=[], history=history)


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
