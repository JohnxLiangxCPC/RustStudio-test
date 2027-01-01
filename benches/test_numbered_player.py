"""A private player stop must stay out of normal latency measurements."""
from copy import deepcopy
from unittest import TestCase

from capture_slice_xruns import cycle_controls
from numbered_player import inspect_hold, offsets
from test_capture_slice_xruns import cycle_take
from test_numbered_zero_reads import TEXT


def trial():
    take = cycle_take()
    take["audio_player_pause"] = dict(
        requested_ms=5, observed_ns=5_000_000, confirmed_ticks=240, offset_ns=10_000_000,
        confirmation_ns=5000, resume_ns=3000,
        packet_offsets=dict(system=[[-128, -112]], microphone=[[-128, -112]]),
        zero_ticks=[[0, -128], [1, 128], [2, 256], [5, 500]])
    take["numbered_returns"] = dict(gap_packets=[1], zero_reads=dict(packets=[
        dict(packet=p, cycle_step=step) for p, step in [(0, None), (1, 256), (2, 128), (5, 128)]]))
    return take


class PlayerTrial(TestCase):
    def test_measure_only_overlap_at_explicit_tick_edges(self):
        self.assertEqual(offsets(TEXT, 5_000_000), [[3, 16]])
        data = trial()
        window = inspect_hold(data)
        self.assertEqual([r["overlap"] for r in window["zero_edges"]], [128, 112, 0])
        self.assertEqual(window["gaps"]["system"], [dict(index=0, ticks=128, gap_frames=128)])
        with self.assertRaises(ValueError):
            cycle_controls([data])
        row, = cycle_controls([data], player_trial=True)
        self.assertTrue(row["continuous_clock"])
        with self.assertRaises(ValueError):
            cycle_controls([cycle_take()], player_trial=True)

    def test_require_matching_clocks_and_confirmed_stop(self):
        original = trial()
        for key, value in (("observed_ns", 4999999), ("offset_ns", 0), ("resume_ns", 90*10**9),
                           ("zero_ticks", []), ("confirmed_ticks", 239)):
            data = deepcopy(original)
            data["audio_player_pause"][key] = value
            with self.assertRaises(ValueError):
                inspect_hold(data)
        for index, column in [(0, 1), (1, 1), (2, 0), (2, 1)]:
            data = deepcopy(original)
            data["audio_player_pause"]["zero_ticks"][index][column] += 1
            with self.assertRaises(ValueError):
                inspect_hold(data)

    def test_no_positive_span_on_repeated_cycle(self):
        data = trial()
        data["numbered_returns"]["zero_reads"]["packets"][-1]["cycle_step"] = 0
        self.assertIsNone(inspect_hold(data)["zero_edges"][-1]["overlap"])
