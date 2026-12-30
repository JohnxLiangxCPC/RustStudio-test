from contextlib import ExitStack
from pathlib import Path
import signal
import unittest
from unittest.mock import call, Mock, patch

import lite_retry_visibility as visibility

from lite_retry_visibility import REASON, checked_change, reported_loss


class VisibilityTests(unittest.TestCase):
    def test_only_one_specific_source_permission_may_change(self):
        default = ("default", "rwxm-")
        hidden = ("33", "-----")
        checked_change([default], [default, hidden], 33)
        for current in ([hidden], [default], [default, ("32", "-----")],
                        [default, ("33", "r----")], [default, hidden, hidden], [("default", "r----"), hidden]):
            with self.subTest(current=current), self.assertRaises(ValueError):
                checked_change([default], current, 33)

    def report(self, reason=REASON, counts="0 0"):
        return ("Lite first failure: stalled\nLite finished first attempt.\n"
                f"Lite retry missing frames: {counts}\nLite second failure: {reason}\n"
                "00003.partial.mp4 may be unplayable.\n")

    def test_missing_input_is_not_required_for_an_unverified_source(self):
        original = dict(ending_frames=dict(microphone=12), missing=dict(Microphone=12))
        with patch("lite_retry_visibility.interrupted_coverage", side_effect=[None, original]):
            self.assertEqual(reported_loss(self.report()), [[0, 12], [0, 0]])
        with patch("lite_retry_visibility.interrupted_coverage", side_effect=[dict(missing=dict(System=1)), original]):
            self.assertEqual(reported_loss(self.report(counts="1 0")), [[0, 12], [1, 0]])

    def test_counts_are_scoped_to_the_retry(self):
        with patch("lite_retry_visibility.interrupted_coverage", return_value=None), self.assertRaises(ValueError):
            reported_loss(self.report(counts="0 12"))

    def test_reject_wrong_reasons_and_stale_files(self):
        for text in (self.report("PipeWire audio access denied."), self.report("Microphone removed"),
                     self.report().replace("00003", "00002"), self.report()+self.report()):
            with self.subTest(text=text), self.assertRaises(ValueError):
                reported_loss(text)


@unittest.skipUnless(hasattr(signal, "pidfd_send_signal"), "Linux pidfd")
class RetryClientGuards(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.task = Path("/proc/42/task/101/schedstat")
        self.graph = {"tone-mic": (33, 104)}
        self.run = Mock(return_value="[]")
        self.os = stack.enter_context(patch.object(visibility, "os"))
        self.os.pidfd_open.return_value = 12
        self.send = stack.enter_context(patch.object(signal, "pidfd_send_signal"))
        stack.enter_context(patch.object(Path, "read_text", return_value="State: T (stopped)"))
        for key, value in (("verify_private", None), ("check_graph", None), ("capture_task", self.task),
                           ("active_client", 71), ("capture_links", {"system": 5, "microphone": 6}),
                           ("verify_recorder", None), ("readable_graph", [("default", "rwxm-")]),
                           ("permissions", [("default", "rwxm-"), ("33", "-----")])):
            stack.enter_context(patch.object(visibility, key, return_value=value))

    def withdraw(self):
        return visibility.hide_source({}, ".", self.run, self.graph, self.task, None, None, None)

    def test_never_stop_a_different_recording(self):
        visibility.verify_recorder.side_effect = ValueError("wrong recorder")
        with self.assertRaisesRegex(ValueError, "wrong recorder"):
            self.withdraw()
        self.send.assert_not_called()
        self.run.assert_called_once_with({}, "pw-dump")
        self.os.close.assert_called_once_with(12)

    def test_permission_readback_failure_still_resumes_the_recorder(self):
        visibility.permissions.side_effect = RuntimeError("readback failed")
        with self.assertRaisesRegex(RuntimeError, "readback failed"):
            self.withdraw()
        self.assertEqual(self.send.call_args_list, [call(12, signal.SIGSTOP), call(12, signal.SIGCONT)])
        self.os.close.assert_called_once_with(12)
        self.assertEqual(self.run.call_args_list, [call({}, "pw-dump"),
                         call({}, "pw-cli", "--", "permissions", "71", "33", "-----")])

    def test_replaced_routes_are_rejected_even_when_the_permission_changed(self):
        visibility.capture_links.side_effect = [{"system": 5, "microphone": k} for k in (6, 7)]
        with self.assertRaisesRegex(ValueError, "route changed"):
            self.withdraw()
        self.send.assert_called_with(12, signal.SIGCONT)
        self.os.close.assert_called_once_with(12)

    def test_hold_duration_is_bounded_even_after_successful_readback(self):
        with patch.object(visibility.time, "monotonic_ns", side_effect=[7, 200_000_007]):
            with self.assertRaisesRegex(RuntimeError, "200 ms"):
                self.withdraw()
        self.send.assert_called_with(12, signal.SIGCONT)
        self.os.close.assert_called_once_with(12)
