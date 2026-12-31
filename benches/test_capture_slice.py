"""Exercise slice comparisons without changing a live task in unit tests."""
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

from capture_slice import begin, finish, inspect, read_slice
from full_hd_capture import trial


class CaptureSliceTests(TestCase):
    def setUp(self):
        self.child = Mock(pid=300)
        self.child.poll.return_value = None
        self.task = Path("/proc/300/task/301")

    def test_slice_fields(self):
        self.assertEqual(read_slice("other: 34\nse.slice   :    2100000\n"), 2100000)
        for text in ("", "se.slice:0", "se.slice:2\nse.slice:3", "se.slice: 0.10", "seXslice: 100"):
            with self.assertRaises(ValueError):
                read_slice(text)

    @patch("capture_slice.sp.run")
    @patch("capture_slice.inspect")
    def test_change_once_and_check_both_ends(self, read, run):
        read.side_effect = [(11, 2100000), (11, 500000), (11, 500000)]
        token = begin(self.child, self.task, "short")
        self.assertEqual(finish(self.child, self.task, token),
                         dict(mode="short", baseline_ns=2100000, active_ns=500000))
        run.assert_called_once_with(["chrt", "--other", "--sched-runtime", "500000", "--pid", "0", "301"],
                                    check=True, timeout=2)

    @patch("capture_slice.sp.run")
    @patch("capture_slice.inspect")
    def test_100us_checks_effective_value_without_falling_back(self, read, run):
        read.side_effect = [(11, 2100000), (11, 100000), (11, 100000)]
        token = begin(self.child, self.task, "100us")
        self.assertEqual(finish(self.child, self.task, token),
                         dict(mode="100us", baseline_ns=2100000, active_ns=100000))
        run.assert_called_once_with(["chrt", "--other", "--sched-runtime", "100000", "--pid", "0", "301"],
                                    check=True, timeout=2)
        read.side_effect = [(11, 2100000), (11, 500000)]
        with self.assertRaisesRegex(ValueError, "not applied"):
            begin(self.child, self.task, "100us")

    @patch("capture_slice.sp.run")
    @patch("capture_slice.inspect")
    def test_control_and_replaced_task(self, read, run):
        read.return_value = (11, 2100000)
        token = begin(self.child, self.task, "inherited")
        self.assertEqual(finish(self.child, self.task, token)["active_ns"], 2100000)
        for unexpected in ((12, 2100000), (11, 500000)):
            read.return_value = unexpected
            with self.assertRaises(ValueError):
                finish(self.child, self.task, token)
        with self.assertRaises(ValueError):
            begin(self.child, self.task, "short")
        run.assert_not_called()

    @patch("capture_slice.sp.run")
    @patch("capture_slice.inspect", return_value=(11, 2100000))
    def test_ignored_runtime_fails(self, read, run):
        with self.assertRaisesRegex(ValueError, "not applied"):
            begin(self.child, self.task, "short")

    @patch("capture_slice.sp.run")
    @patch("capture_slice.inspect", return_value=(11, 500000))
    @patch("capture_slice.leader_slice", return_value=2100000)
    def test_native_only_observes_worker_and_leader(self, leader, read, run):
        token = begin(self.child, self.task, "native")
        self.assertEqual(finish(self.child, self.task, token),
                         dict(mode="native", leader_ns=2100000, active_ns=500000))
        leader.return_value = 500000
        with self.assertRaises(ValueError):
            finish(self.child, self.task, token)
        with self.assertRaises(ValueError):
            begin(self.child, self.task, "native")
        leader.return_value = 2100000
        read.return_value = (11, 2100000)
        with self.assertRaises(ValueError):
            begin(self.child, self.task, "native")
        run.assert_not_called()

    def test_not_a_recorder_worker(self):
        for task in (Path("/proc/300/task/300"), Path("/proc/301/task/302")):
            with self.assertRaises(ValueError):
                inspect(self.child, task)
        with patch.object(Path, "read_bytes", return_value=b"pipewire-audio\n"), \
                patch("capture_slice.os.sched_getscheduler", return_value=3):
            with self.assertRaises(ValueError):
                inspect(self.child, self.task)

    def test_only_uninterrupted_paired_load(self):
        options = dict(extra_encoder=True, encoder_nice=0, paired_workers=True, trace_cycles=True,
                       capture_slice="inherited")
        for invalid in (dict(extra_encoder=False), dict(encoder_batch=True), dict(encoder_nice=5),
                        dict(server_pause_ms=6), dict(paired_workers=False), dict(capture_slice="other"),
                        dict(capture_slice="native"), dict(capture_slice="native", aac_edits=True),
                        dict(capture_slice="native", decode_audio_gaps=True)):
            with self.assertRaisesRegex(ValueError, "slice comparison"):
                trial(None, None, None, None, {}, **(options | invalid))
