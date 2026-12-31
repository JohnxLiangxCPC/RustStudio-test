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

    def test_loss_regions_preserve_unknowns_and_separate_unpaused_recordings(self):
        from audio_hold_report import loss_regions

        edges = [[-140, -252], [-128, -240], [0, -112], [240, 128], [252, 140]]
        pause = dict(requested_ms=5, observed_ns=5_000_000, confirmed_ticks=240,
                     confirmation_ns=100_000, resume_ns=100_000,
                     packet_offsets=dict(system=edges, microphone=[]))
        gaps = [dict(start=i*128, frames=64, prior_frames=64, driver_step=128,
                     wait_ns=2_000_000 if i == 2 else 0, xrun_delta=int(i == 2)) for i in range(5)]
        losses = [dict(start=i*128, frames=64, inputs=dict(system=[i])) for i in range(5)]
        losses.append(dict(start=640, frames=8, inputs=dict(system=[])))
        tracks = dict(system=dict(gaps=gaps), microphone=dict(gaps=[]))
        t = dict(stage="complete", cycles=tracks, audio_server_pause=pause,
                 aac_losses=losses, capture=dict(system=328, microphone=0, both=0))
        r = loss_regions(t)["frames"]["system"]
        self.assertEqual(r["before"]["flat"]["below"], 64)
        self.assertEqual(r["after"]["flat"]["below"], 64)
        self.assertEqual(r["boundary"]["flat"]["below"], 128)
        self.assertEqual(r["overlap"]["rise"]["reached"], 64)
        self.assertEqual(r["unmatched"]["unknown"]["unknown"], 8)
        with self.assertRaisesRegex(ValueError, "conflicting"):
            loss_regions(dict(t, audio_player_pause=pause))
        del t["audio_server_pause"]
        r = loss_regions(t)["frames"]["system"]
        self.assertEqual(r["control"]["flat"]["below"], 256)
        self.assertEqual(r["control"]["rise"]["reached"], 64)

        # A broken clock cannot borrow a delta from a strict capture.
        del t["cycles"]
        t.update(stage="profile", packets=tracks, discontinuity={})
        r = loss_regions(t)["frames"]["system"]
        self.assertEqual(r["control"]["unknown"]["reached"], 64)
        bound = dict(minimum=0, maximum=0, observations=[1, 1])
        t["discontinuity"]["unaligned"] = dict(gap_bounds=dict(system=[bound]*5, microphone=[]))
        r = loss_regions(t)["frames"]["system"]
        self.assertEqual(r["control"]["flat"]["reached"], 64)
        t["capture"]["system"] -= 1
        with self.assertRaisesRegex(ValueError, "coverage"):
            loss_regions(t)

    def test_joint_counter_flat_loss_requires_both_readings_and_splits_empty_markers(self):
        from audio_hold_report import loss_regions

        gap = dict(start=0, frames=256, prior_frames=128, driver_step=384, wait_ns=0, xrun_delta=0,
                   empty="positioned", empty_span=dict(offset=128, frames=128))
        other = dict(gap, empty="none")
        tracks = dict(system=dict(gaps=[gap]), microphone=dict(gaps=[other]))
        t = dict(stage="complete", cycles=tracks, capture=dict(system=256, microphone=256, both=256),
                 aac_losses=[dict(start=0, frames=256, inputs=dict(system=[0], microphone=[0]))])
        counts = dict(frames=256, empty=dict(neither=128, system_only=128))
        self.assertEqual(loss_regions(t)["shared_flat"], dict(control=counts))
        t["audio_server_pause"] = dict(requested_ms=5, observed_ns=5_000_000, confirmed_ticks=240,
                                      confirmation_ns=10, resume_ns=10,
                                      packet_offsets=dict(system=[[-120, 24]], microphone=[[300, 444]]))
        self.assertEqual(loss_regions(t)["shared_flat"], dict(mixed=counts))
        for change in (dict(xrun_delta=None), dict(xrun_delta=1), dict(wait_ns=None), dict(wait_ns=2666667)):
            tracks["microphone"]["gaps"] = [dict(other, **change)]
            self.assertEqual(loss_regions(t)["shared_flat"], {})
        t["capture"]["both"] -= 1
        with self.assertRaisesRegex(ValueError, "shared losses"):
            loss_regions(t)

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
