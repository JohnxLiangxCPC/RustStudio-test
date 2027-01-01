"""Keep runnable waits, blocking polls, and repeated profiler snapshots independent."""
from copy import deepcopy
from unittest import TestCase

from numbered_paths import gap_paths, observations, relative_to_poll
from test_full_hd_empty_returns import recorder_pair


def fixture():
    tracks = recorder_pair()["packets"]
    gap = dict(packet=4, start=40, frames=256, shared=256, rejected=[False, False], wait_ns=100)
    event = dict(packet=4, gap=True, step=384, delivery=None, timing=[])
    run = dict(packet=4, preceding_gap=dict(fully_received=True), read=dict(both=128))
    return tracks, dict(source_edges=dict(gaps=[gap]), route=dict(events=[event]), silence=[run])


class Paths(TestCase):
    def test_distinct_waits_and_exact_return_packet(self):
        tracks, info = fixture()
        row, = gap_paths(tracks, info)
        self.assertEqual(row["silent_frames"], 128)
        self.assertEqual(row["system"]["runnable_ns"], 100)
        self.assertEqual(row["system"]["final_ns"], 2_000_000)
        self.assertEqual(row["empty_poll"]["wait_ns"], 5_500_000)
        self.assertEqual([len(p["samples"]) for p in row["timing"]], [0]*6)
        info["silence"][0]["preceding_gap"]["fully_received"] = False
        self.assertIsNone(gap_paths(tracks, info)[0]["silent_frames"])
        info["route"] = dict(status="discontinuous")
        self.assertIsNone(gap_paths(tracks, info)[0]["timing"])
        tracks["microphone"]["gaps"].clear()
        row, = gap_paths(tracks, info)
        self.assertIsNone(row["microphone"])
        self.assertIsNone(row["empty_poll"])
        self.assertEqual(row["system"]["final_ns"], 2_000_000)

    def test_repeated_snapshots_cannot_reuse_an_old_signal(self):
        signal = dict(state="wake_before_signal", signal_state="current", signal_ns=100_000, xruns=0)
        stale = dict(signal, signal_state="repeated")
        fresh = dict(signal, state="ordered", signal_ns=900_000, xruns=2)
        samples = [dict(monitor=s) for s in (signal, stale, fresh)]
        event = dict(step=384, timing=[dict(offset=-128, samples=samples)])
        poll = dict(exit_ns=[-2_000_000, -1_990_000], wait_ns=5_500_000)
        points = observations(event, poll)
        self.assertEqual(points[2], dict(offset=-256, samples=[]))
        rows = [r["monitor"] for r in points[3]["samples"]]
        self.assertEqual([r["xruns"] for r in rows], [0, 0, 2])
        self.assertEqual([r["empty_poll"] for r in rows], ["inside", None, "after"])
        self.assertIsNone(observations(dict(step=384), poll))
        self.assertIsNone(relative_to_poll(-128, 0, None))

    def test_respect_uncertainty_at_both_boundaries(self):
        poll = dict(exit_ns=[-2_000_000, -1_990_000], wait_ns=500_000)
        for delay, expected in [(0, "before"), (170_000, "uncertain"), (300_000, "inside"),
                                (660_000, "uncertain"), (750_000, "after")]:
            self.assertEqual(relative_to_poll(-128, delay, poll), expected)

    def test_mismatched_wait_or_driver_and_ambiguous_peers(self):
        for edit in (dict(wait_ns=101), dict(driver_step=128)):
            tracks, info = fixture()
            tracks["system"]["gaps"][0].update(edit)
            with self.assertRaises(ValueError):
                gap_paths(tracks, info)
        tracks, info = fixture()
        peer = tracks["microphone"]["gaps"]
        peer.append(dict(deepcopy(peer[0]), empty="none"))
        with self.assertRaises(ValueError):
            gap_paths(tracks, info)
