from unittest import TestCase

from fixture_callback_report import band, intervening, report
from test_fixture_intact_report import sample


def example():
    t = sample()
    for name, track in t["cycles"].items():
        for i, edge in enumerate(t["fixture_steps"][name]["edges"]):
            gap = track["gaps"][i]
            gap["dispatch"] = dict(intervening=0, poll_ns=dict(wait=10666667),
                                   handoff_ns=dict(total=140))
            ready = dict(available=1, queued_buffers=0, queued_size=0, buffered_frames=0)
            queues = dict(prior=dict(ready, available=edge["native"]["available"][0]),
                          next=ready, successor=dict(ready, available=0))
            post = dict(clock="accepted", successor_clock="accepted", scheduler=dict(runnable_wait_ns=0))
            step = dict(frames=256, cycle_step=256, driver_step=256, timestamp_offset=0, net_timestamp_offset=256)
            edge.update(queue=0, buffer=0, dequeues=dict(queues=queues, post=post, successor=step))
    return t


class Callbacks(TestCase):
    def test_gap_and_covered_following_transition_stay_separate(self):
        t = example()
        data = report(t)
        self.assertEqual(data["states"], dict(compared=2))
        self.assertIn(["callbacks", ("none", "none"), 2], data["groups"])
        self.assertIn(["final_wait", ("two_or_more", "two_or_more"), 2], data["groups"])
        self.assertIn(["xruns", ((0, 1, 1), (0, 1, 1)), 1], data["groups"])
        self.assertIn(["xruns", ((0, 1, 0), (0, 1, 0)), 1], data["groups"])
        t["cycles"]["system"]["gaps"][0]["dispatch"].update(
            intervening=2, counts=dict(with_callback=1),
            earlier=dict(callback=dict(count=1, routes=["peer_pcm"])))
        self.assertIn(["callbacks", ("peer_pcm", "none"), 1], report(t)["groups"])

    def test_exclusions_and_unavailable_coverage(self):
        for reason in ("missing_trace", "other_wait", "unconfirmed_after"):
            t = example()
            if reason == "missing_trace":
                del t["fixture_steps"]["system"]["edges"][0]["dequeues"]
            elif reason == "other_wait":
                span = t["period_workers"]["gap_windows"]["microphone"][0]
                span["wait_bounds_ns"]["capture"] = [0, 6000000]
                span["paired"] = "short_unknown"
            else:
                t["one_packet"][0]["intact"]["after"] = dict(state="outside")
            self.assertEqual(report(t)["states"], {reason: 1, "compared": 1})

    def test_wrong_successor_or_shifted_queue_fails(self):
        for key in ("cycle_step", "timestamp_offset", "driver_step", "queued_size", "available", "clock"):
            t = example()
            data = t["fixture_steps"]["system"]["edges"][0]["dequeues"]
            if key in ("queued_size", "available"):
                data["queues"]["next"][key] += 1
            elif key == "clock":
                data["post"][key] = "rejected"
            else:
                data["successor"][key] += 1
            with self.subTest(key=key), self.assertRaises(ValueError):
                report(t)

    def test_callback_absence_needs_a_complete_count(self):
        self.assertEqual(intervening({}), "unknown")
        d = dict(intervening=1, counts=dict(with_callback=0))
        self.assertEqual(intervening(d), "no_audio")
        d["counts"]["with_callback"] = 1
        self.assertEqual(intervening(d), "unattributed")
        d["earlier"] = dict(callback=dict(count=1, routes=["no_buffer"]))
        self.assertEqual(intervening(d), "no_buffer")
        d["earlier"]["callback"]["routes"] = ["no_buffer", "peer"]
        with self.assertRaises(ValueError):
            intervening(d)
        self.assertEqual([band(t, 128) for t in (2666666, 2666667, 5333333, 5333334)],
                         ["short", "one", "one", "two_or_more"])
