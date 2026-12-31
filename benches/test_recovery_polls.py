"""Keep the interval across polls and the timer's sub-microsecond uncertainty."""
import unittest

from recovery_polls import analyze, poll
from test_full_hd_empty_returns import fixture
from test_full_hd_repeat_report import with_timers


def dispatch():
    cb = dict(count=1, routes=["empty_sized"], before_ns=30, wait_ns=50, after_ns=20,
              before_first_ns=95, wall_ns=100)
    return dict(intervening=1, counts=dict(with_callback=1, timeouts=0, interrupted=0),
                earlier=dict(callback=cb), callback_cycle_ns=[100, 130],
                poll_ns=dict(before=20, wait=50, after=30, between_polls=60, intervening=100))


def sample():
    t = with_timers()
    f = fixture()
    t.update(packets=f["packets"], aac_losses=f["aac_losses"])
    for track in t["packets"].values():
        track["gaps"][0]["dispatch"] = dispatch()
    data = t["discontinuity"]["unaligned"]
    data.update(observations=8, repeated_edges=2)
    data["repeat_windows"]["edges"] = 4
    w, = data["repeat_details"]
    w.update(edges=4, exact=dict(system=0, microphone=0), partial=dict(system=[], microphone=[]))
    w["steps"].insert(2, w["steps"][1].copy())
    trace = t["driver_deadlines"]
    trace.update(clocks=8, duplicate_rows=2)
    trace["repeats"][0].update(copies=3, events=[
        dict(recover=False, status="triggered", cycle_delta=0),
        dict(recover=True, status="finished", cycle_delta=0),
        dict(recover=False, status="finished", cycle_delta=1)])
    return t


class RecoveryPolls(unittest.TestCase):
    def test_bound_all_slack_and_clock_rounding(self):
        r = poll(dispatch(), 2_000_000, 2_000_000)
        self.assertEqual(r["wait_return_ns"], [2_000_000-80-10418, 2_000_000+10+10418])
        self.assertEqual(r["first_callback_ns"], [2_000_000-65-10418, 2_000_000+25+10418])
        self.assertEqual(r["wait_return_minus_log_ns"], [-80-10418-999, 10+10418])

    def test_missing_is_not_zero(self):
        self.assertIsNone(poll(dict(dispatch(), intervening=2), 1, 0))
        self.assertIsNone(poll(dict(dispatch(), callback_cycle_ns=None), 1, 0))
        d = dispatch()
        d["earlier"]["callback"]["routes"] = ["peer_empty"]
        self.assertIsNone(poll(d, 1, 0))

    def test_reject_inconsistent_times(self):
        for key, value in (("before_first_ns", 79), ("before_first_ns", 101), ("after_ns", 21), ("wait_ns", True)):
            d = dispatch()
            d["earlier"]["callback"][key] = value
            with self.assertRaises(ValueError):
                poll(d, 1, 0)

    def test_keep_failed_status_and_unresolved_inputs(self):
        t = sample()
        t["packets"]["microphone"]["gaps"][0]["dispatch"]["intervening"] = 2
        r = analyze(t)
        self.assertFalse(r["continuous_clock"])
        item, = r["matched"]
        self.assertEqual(item["target_ns"], 5333433)
        self.assertIsNone(item["polls"]["microphone"])
        self.assertNotIn("ready_ns", item)
        t["driver_deadlines"]["repeats"][0]["events"][0]["cycle_delta"] = 1
        self.assertEqual(analyze(t)["matched"], [])
        self.assertIsNone(analyze(dict(stage="complete")))

    def test_cross_check_recovery(self):
        t = sample()
        event = dict(offset_ns=5333433, before={}, status="finished", start_ns=999400,
                     ready_ns=1000100, finish_ns=1001020, log_minus_start_ns=600, next_log_minus_finish_ns=-20)
        t["driver_deadlines"]["timeline"] = [event]
        self.assertEqual(analyze(t)["matched"][0]["finish_ns"], 1001020)
        for key in ("offset_ns", "log_minus_start_ns", "next_log_minus_finish_ns", "finish_ns"):
            event[key] += 1
            with self.assertRaises(ValueError):
                analyze(t)
            event[key] -= 1
