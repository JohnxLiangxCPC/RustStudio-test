import unittest

from lite_steady_poll import event_timing, relative_position, short_waits


TICKS = [dict(stamp=10_000_000*i) for i in range(3)]


def entry(wait):
    phases = {k: dict(wall_ns=n, cpu_ns=None) for k, n in zip(("before", "wait", "after"), (10, wait, 5))}
    poll = dict(spa_phases=phases, until_dequeue_ns=wait+30, intervening_polls=0)
    return dict(index=4, packet=dict(poll=poll, dequeue_ns=[18, 20]), ticks=[0, 2],
                dispatch=dict(wait="short", prior_from_first_ns=[-12, -10], wake_ns=0),
                prior_frames=480, wait_ns=100, signals=[dict(signal_ns=-90, wake_ns=0)]*2,
                bracket=["inside", "inside"])


class ShortWaits(unittest.TestCase):
    def test_half_open_event_interval_keeps_both_clock_bounds(self):
        for n, label in ((-1, "before"), (0, "uncertain"), (1, "inside"), (9, "inside"),
                         (10, "uncertain"), (11, "after"), (None, "unknown")):
            self.assertEqual(relative_position(n, [0, 1], 10), label)
        with self.assertRaises(ValueError):
            relative_position(1, [2, 1], 10)

    def test_same_wake_does_not_resolve_conflicting_signals(self):
        row = entry(10_000_000)
        result = event_timing(row, TICKS)
        self.assertEqual((result["first"], result["signal"], result["wake"]), ("inside", "inside", "after"))
        row["signals"][0] = dict(signal_ns=-89, wake_ns=0)
        self.assertEqual(event_timing(row, TICKS)["signal"], "unknown")
        row["dispatch"]["wake_ns"] = None
        self.assertEqual(event_timing(row, TICKS)["wake"], "unknown")
        row["packet"]["poll"]["until_dequeue_ns"] = 10
        with self.assertRaises(ValueError):
            event_timing(row, TICKS)

    def test_separate_unobserved_from_zero_wait_and_omit_nonqualifying_rows(self):
        missing = entry(0)
        missing["packet"].pop("poll")
        result = short_waits([missing, entry(0), entry(10_000_000), dict(scope="outside"),
                              dict(dispatch=dict(wait="long"))], TICKS)
        self.assertEqual(result["final"], dict(unknown=1, short=1, long=1))
        self.assertEqual(result["peak"]["final_ns"], 10_000_000)
        self.assertEqual(result["earlier"], dict(none=2))
