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

    def test_priority_probe_changes_only_the_shared_active_encoder(self):
        for pressure, target, options in ((4, 10, {}), (3, 0, dict(pause_encoder=True)),
                                          (3, 10, dict(separate_encoder=True)), (3, -1, {}), (3, False, {})):
            with self.assertRaises(ValueError):
                run(None, None, 512, trace=True, pressure=pressure, encoder_nice=target, **options)

    def test_priority_pair_reverses_order_and_requires_the_same_capture_cpu(self):
        from lite_steady_encoder import priority_pair

        def trial(*args, pressure, encoder_nice, second_driver, second_period, **kwargs):
            return dict(take("shared", 1), attempt=pressure, worker_nice=0, encoder_nice=encoder_nice,
                        second_driver=second_driver, second_period=second_period, pause_encoder=False,
                        encoder=dict(cpu_ns=100))
        with patch("lite_steady.run", side_effect=trial) as runner:
            a, b = priority_pair(None, None, 3, "system")
            self.assertEqual([a["encoder_nice"], b["encoder_nice"]], [0, 10])
            pair = priority_pair(None, None, 6, "microphone", wide=True)
            self.assertEqual([c.kwargs["wide"] for c in runner.call_args_list], [False, False, True, True])
            self.assertEqual([r["encoder_nice"] for r in pair], [10, 0])
        for changed in (dict(encoder_nice=0), dict(capture_cpu=3, encoder_cpu=3), dict(encoder_frames=0),
                        dict(worker_nice=19), dict(second_driver="microphone"), dict(encoder=dict(cpu_ns=0))):
            with patch("lite_steady.run", side_effect=[a, dict(b, **changed)]), self.assertRaises(ValueError):
                priority_pair(None, None, 3, "system")

    def test_sustained_sample_requires_both_measured_threads_and_wide_clocks(self):
        from lite_steady_encoder import priority_pair

        args = dict(trace=True, pressure=3, encoder_nice=0, second_driver="system",
                    second_period=128, wide=True, sustained=True, tones=True)
        for invalid in (dict(wide=False), dict(tones=False), dict(encoder_nice=None),
                        dict(second_period=None), dict(second_period=256), dict(sustained=1)):
            with self.assertRaises(ValueError):
                run(None, None, 512, **(args | invalid))

        def trial(*args, pressure, encoder_nice, second_driver, second_period, sustained, **kwargs):
            return dict(take("shared", 1), attempt=pressure, worker_nice=0, encoder_nice=encoder_nice,
                        second_driver=second_driver, second_period=second_period, pause_encoder=False,
                        encoder=dict(cpu_ns=100), schedule=dict(worker=dict(elapsed_ns=duration)),
                        sustained=sustained)
        with patch("lite_steady.run", side_effect=trial):
            duration = 18_000_000_000
            pair = priority_pair(None, None, 6, "microphone", wide=True, sustained=True)
            self.assertEqual([r["encoder_nice"] for r in pair], [10, 0])
            for duration in (17_999_999_999, 19_000_000_000):
                with self.assertRaisesRegex(ValueError, "incomplete sustained"):
                    priority_pair(None, None, 6, "microphone", wide=True, sustained=True)

    def test_defer_requires_full_pause_and_phase_measurements(self):
        for kw in (dict(pause_encoder=False, phases=True), dict(pause_encoder=True)):
            with self.assertRaises(ValueError):
                run(None, None, 512, trace=True, pressure=4, defer_exit=True, **kw)

    def test_mirror_the_pause_order_and_check_extent(self):
        from lite_steady_encoder import run_exit_pair

        def trial(*args, defer_exit, **kwargs):
            return dict(stage="complete", worker_nice=19, capture_cpu=1, encoder_cpu=1,
                        defer_exit=defer_exit, encoder_frames=0,
                        encoder=dict(cpu_ns=0, inner_ns=(20 if defer_exit else 2)*10**9))

        with patch("lite_steady.run", side_effect=trial):
            for n in (4, 5):
                for reverse in (False, True):
                    a, b = run_exit_pair(None, None, n, reverse=reverse)
                    self.assertEqual(a["defer_exit"], (n == 5) != reverse)
                    self.assertNotEqual(a["defer_exit"], b["defer_exit"])
        short = trial(defer_exit=True)
        short["encoder"]["inner_ns"] = 2*10**9
        with patch("lite_steady.run", return_value=short), self.assertRaises(ValueError):
            run_exit_pair(None, None, 5)
