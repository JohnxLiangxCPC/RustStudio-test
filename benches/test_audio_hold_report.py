"""Keep target times, observed entry and packet bracket overlap separate."""
from unittest import TestCase

from audio_hold_report import compare, relative_to_hold


def sample():
    p = dict(requested_ms=5, observed_ns=5_010_000, confirmed_ticks=240, offset_ns=10_000_000,
             packet_offsets=dict(system=[[-256, -240], [-8, 8]], microphone=[[240, 256]]))
    cycles = dict(system=dict(gaps=[dict(driver_step=256, frames=128)]*2),
                  microphone=dict(gaps=[dict(driver_step=256, frames=128)]))
    events = [dict(offset_ns=10_000_000, start_ns=0, ready_ns=5_010_000, finish_ns=5_020_000),
              dict(offset_ns=9_999_999, start_ns=-2, ready_ns=1, finish_ns=1000),
              dict(offset_ns=15_010_000)]
    trace = dict(recovery=dict(flagged=3), timeline=events)
    return dict(stage="complete", driver_deadlines=trace, audio_player_pause=p, cycles=cycles)


class TestAudioHoldReport(TestCase):
    def test_half_open_bounds_and_unobserved_entry(self):
        r = compare(sample())
        self.assertEqual(r["packet_brackets"], dict(system=[dict(index=1, ticks=240, gap_frames=128)], microphone=[]))
        self.assertEqual(r["targets_inside"], [0])
        self.assertEqual(r["ready_inside"], [1])
        self.assertEqual(r["ready_unknown"], [2])

    def test_hold_boundaries_include_signal_uncertainty(self):
        p = dict(offset_ns=110, observed_ns=100, confirmation_ns=10, resume_ns=20)
        for a, b, location in ((10, 99, "before_stop_request"), (10, 100, "boundary"),
                               (100, 109, "boundary"), (110, 209, "confirmed_hold"),
                               (209, 210, "boundary"), (215, 229, "boundary"), (230, 231, "after_resume"),
                               (50, 290, "boundary")):
            self.assertEqual(relative_to_hold(p, a, b), location)
        for bad in ((p, 3, 2), (p | dict(confirmation_ns=111), 0, 2), (p, True, 2)):
            with self.assertRaises(ValueError):
                relative_to_hold(*bad)

    def test_conflicting_control(self):
        t = sample()
        t["audio_server_pause"] = t["audio_player_pause"]
        with self.assertRaises(ValueError):
            compare(t)
        del t["audio_player_pause"]
        with self.assertRaises(ValueError):
            compare(t)
        t["driver_deadlines"]["pause"] = {}
        self.assertEqual(compare(t)["child"], "server")

    def test_incomplete_or_inconsistent_clock(self):
        t = sample()
        for change in (dict(requested_ms=6), dict(confirmed_ticks=242), dict(observed_ns=True)):
            with self.assertRaises(ValueError):
                compare(dict(t, audio_player_pause=dict(t["audio_player_pause"], **change)))
        t["cycles"]["system"]["gaps"][0]["driver_step"] = 257
        with self.assertRaises(ValueError):
            compare(t)

    def test_control_cannot_hide_omissions(self):
        t = sample()
        del t["audio_player_pause"]
        self.assertEqual(compare(t), dict(continuous_clock=True, recoveries=3))
        t["driver_deadlines"]["timeline"].pop()
        with self.assertRaises(ValueError):
            compare(t)
