"""Fixture-only pause and replay bounds, without signaling a real process."""
from pathlib import Path
from types import SimpleNamespace
import signal
import unittest
from unittest.mock import Mock, call, patch

import audio_server_hold as server
import full_hd_capture as hd


class AudioServerHold(unittest.TestCase):
    def test_pause_requires_a_traced_dedicated_time_slot(self):
        for options in (dict(trace_cycles=False), dict(reference_pause=True), dict(trace_encoder=True),
                        dict(server_pause_ms=0), dict(server_pause_ms=101)):
            opts = dict(trace_cycles=True, server_pause_ms=8)
            opts.update(options)
            with self.assertRaisesRegex(ValueError, "test audio server pause"):
                hd.trial(None, None, None, None, {}, **opts)

    def test_midpoint_pause_requires_locked_switch_and_verified_encoder_priority(self):
        from full_hd_player import SCHEDULE
        opts = dict(temporary_player=128, player_frames=256, recorder_lock=True, player_first=True,
                    numbered_returns=True, trace_cycles=True, paired_workers=True,
                    decode_audio_gaps=True, aac_edits=True, server_pause_ms=14)
        self.assertFalse(any(16 < t < 44 for t in SCHEDULE))
        with patch.object(hd, "ExitStack", side_effect=RuntimeError("start trial")):
            with self.assertRaisesRegex(RuntimeError, "start trial"):
                hd.trial(None, None, None, None, {}, **opts)
            loaded = dict(opts, extra_encoder=True, encoder_nice=0)
            with self.assertRaisesRegex(RuntimeError, "start trial"):
                hd.trial(None, None, None, None, {}, **loaded)
            for change in (dict(encoder_batch=True), dict(encoder_fps=20), dict(encoder_nice=10),
                           dict(trace_encoder=True)):
                with self.assertRaisesRegex(ValueError, "test audio server pause"):
                    hd.trial(None, None, None, None, {}, **(loaded | change))
            for key in ("player_first", "recorder_lock", "numbered_returns", "paired_workers", "extra_encoder"):
                with self.subTest(key=key), self.assertRaisesRegex(ValueError, "test audio server pause"):
                    hd.trial(None, None, None, None, {}, **(opts | {key: not opts.get(key)}))

    def test_private_player_requires_a_dedicated_control(self):
        for change in (dict(player_pause_ms=101), dict(player_pause_ms=True), dict(server_pause_ms=8),
                       dict(reference_pause=True), dict(trace_driver_timers=False), dict(trace_encoder=True)):
            options = dict(trace_cycles=True, trace_driver_timers=True, player_frames=128, player_pause_ms=8)
            options.update(change)
            with self.assertRaisesRegex(ValueError, "private player pause"):
                hd.trial(None, None, None, None, {}, **options)

    def test_only_live_player_with_expected_tone_and_latency_is_eligible(self):
        tone = Path("private/tone.wav")
        command = ["pw-play", "--target", "0", "--latency", "128", tone]
        child = SimpleNamespace(args=command, poll=Mock(return_value=None), pid=42)
        with patch("os.pidfd_open") as opened:
            for file in (Path("other/tone.wav"), Path("private/silence.wav")):
                with self.assertRaises(ValueError):
                    server.hold_player(child, file, 8)
            child.args = command[:3]+[tone]
            with self.assertRaises(ValueError):
                server.hold_player(child, tone, 8)
            child.args = command
            child.poll.return_value = 0
            with self.assertRaises(ValueError):
                server.hold_player(child, tone, 8)
            opened.assert_not_called()

    def test_resume_and_close_on_interrupted_observation(self):
        config = Path("audio.conf")
        child = SimpleNamespace(args=["pipewire", "-c", config], poll=Mock(return_value=None), pid=42)
        with (patch("os.pidfd_open", return_value=77) as opened,
              patch("os.close") as close, patch("signal.pidfd_send_signal") as send,
              patch("pathlib.Path.read_text", side_effect=["State:\tT (stopped)", "State:\tS"]),
              patch("time.sleep")):
            with self.assertRaises(ValueError):
                server.hold(child, Path("video.conf"), 8)
            opened.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
                server.hold(child, config, 8)
            self.assertEqual(send.call_args_list, [call(77, signal.SIGSTOP), call(77, signal.SIGCONT)])
            close.assert_called_once_with(77)

    def test_encoder_cpu_bracketed_by_confirmed_hold(self):
        config = Path("audio.conf")
        child = SimpleNamespace(args=["pipewire", "-c", config], poll=Mock(return_value=None), pid=42)
        encoder = SimpleNamespace(poll=Mock(return_value=None))
        with (patch("os.pidfd_open", return_value=77), patch("os.close"),
              patch("signal.pidfd_send_signal") as send, patch("time.sleep"),
              patch("pathlib.Path.read_text", return_value="State:\tT (stopped)"),
              patch("time.monotonic_ns", side_effect=[0, 10, 8000010, 8000020]),
              patch("encoder_activity.process_clock", return_value=9),
              patch("time.clock_gettime_ns", side_effect=[100, 103, 108, 115])):
            _, bounds = server.loaded_hold(child, config, 8, encoder)
            self.assertEqual(bounds, dict(inner_ns=5, outer_ns=15))
            self.assertEqual(send.call_args_list, [call(77, signal.SIGSTOP), call(77, signal.SIGCONT)])

    def test_resume_on_encoder_sampling_error(self):
        config = Path("audio.conf")
        child = SimpleNamespace(args=["pipewire", "-c", config], poll=Mock(return_value=None), pid=42)
        with (patch("os.pidfd_open", return_value=77), patch("os.close") as close,
              patch("signal.pidfd_send_signal") as send, patch("time.sleep"),
              patch("pathlib.Path.read_text", return_value="State:\tT (stopped)"),
              patch("encoder_activity.process_clock", return_value=9),
              patch("time.clock_gettime_ns", side_effect=[100, OSError("clock")])):
            with self.assertRaises(OSError):
                server.loaded_hold(child, config, 8, Mock())
            self.assertEqual(send.call_args_list[-1], call(77, signal.SIGCONT))
            close.assert_called_once_with(77)

    def test_paired_worker_windows_exclude_signal_transition_costs(self):
        from lite_paired_schedule import Timeline
        ms = 1_000_000
        rows = [(i*ms, i*ms+10, (i, i*3, i), (i, i*5, i)) for i in range(150)]
        out = server.worker_windows((55*ms, 58*ms, 66*ms, 67*ms), Timeline(rows))
        for phase, span in (("before", 50), ("during", 8), ("after", 50)):
            row = out[phase]
            self.assertEqual(row["duration_ns"], span*ms)
            self.assertEqual(row["inner"]["server"][1], 3*(span-1))
            self.assertEqual(row["outer"]["capture"][1], 5*(span+1))

    def test_sparse_worker_samples_keep_unknown_lower_bound(self):
        from lite_paired_schedule import Timeline
        ms = 1_000_000
        rows = [(i*ms, i*ms+2, (i, 0, i), (i, 10, i)) for i in (0, 54, 75, 140)]
        timeline = Timeline(rows)
        out = server.worker_windows((55*ms, 58*ms, 66*ms, 67*ms), timeline)
        self.assertIsNone(out["during"]["inner"])
        self.assertEqual(out["during"]["outer"]["capture"], [21, 0, 21])
        with self.assertRaisesRegex(ValueError, "outside worker"):
            server.worker_windows((55*ms, 58*ms, 95*ms, 96*ms), timeline)
        with self.assertRaisesRegex(ValueError, "boundaries"):
            server.worker_windows((55, 54, 56, 57), timeline)

    def test_report_signed_distances_for_each_input_on_a_common_clock(self):
        text = ("system gap trace: 1 intervals, 0 omitted\n"
                "system gap cycles: 470 to 990, missing 40 input frames\n"
                "microphone gap trace: 0 intervals, 0 omitted\n")
        stop = (9_000_000, 10_000_000, 20_000_000, 21_000_000)
        observed = server.describe(stop, 1_000_000, 22_000_000, text)
        self.assertEqual(observed, dict(offset_ns=9_000_000, observed_ns=10_000_000, confirmed_ticks=480,
                                        confirmation_ns=1_000_000, resume_ns=1_000_000,
                                        packet_offsets=dict(system=[[-10, 30]], microphone=[])))
        with self.assertRaises(ValueError):
            server.describe(stop, 10_000_000, 22_000_000, text)
