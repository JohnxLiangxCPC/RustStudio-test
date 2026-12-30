import signal
import unittest
from unittest.mock import Mock, call, patch

from lite_steady import run
from lite_steady_encoder import compare, hold_child
from test_lite_steady_placement import take


class EncoderPause(unittest.TestCase):
    def test_resume_on_failed_stop_confirmation_and_failed_observation(self):
        child = Mock()
        with patch("lite_steady_encoder.wait_for", side_effect=[RuntimeError, True]):
            for _ in range(2):
                with self.assertRaises(RuntimeError):
                    with hold_child(child, None, True):
                        raise RuntimeError("sample failed")
        with hold_child(child, None, False):
            pass
        self.assertEqual(child.send_signal.call_args_list, [call(signal.SIGSTOP), call(signal.SIGCONT)]*2)

    def test_compare_cpu_time_and_progress_in_both_orders(self):
        active = dict(take("shared", 2), pause_encoder=False, encoder=dict(cpu_ns=99), shared=dict(holes=1))
        paused = dict(take("shared", 1), pause_encoder=True, encoder=dict(cpu_ns=0),
                      encoder_frames=0, shared=dict(holes=0))
        active["inputs"]["system"]["missing"] = 1
        expected = dict(xruns=[2, 3], missing=[1, 1], weak=[1, 1], holes=1, wait_ms_per_s=-25)
        self.assertEqual(compare(4, [active, paused]), expected)
        self.assertEqual(compare(4, [paused, active]), expected)
        for bad in (dict(encoder_frames=1), dict(encoder=dict(cpu_ns=1)), dict(encoder_cpu=3),
                    dict(pause_encoder=False), dict(worker_nice=0), dict(attempt=3)):
            with self.assertRaises(ValueError):
                compare(4, [active, dict(paused, **bad)])
        with self.assertRaises(ValueError):
            compare(4, [dict(active, encoder_frames=0), paused])

    def test_pause_requires_an_explicit_shared_load(self):
        for kw in (dict(), dict(pressure=4, separate_encoder=True)):
            with self.assertRaises(ValueError):
                run(None, None, 512, trace=True, pause_encoder=True, **kw)
        with self.assertRaises(ValueError):
            run(None, None, 512, trace=True, pressure=3, pause_encoder=0)
