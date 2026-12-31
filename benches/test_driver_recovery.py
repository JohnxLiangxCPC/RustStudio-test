"""Exercise recovery timing without accepting a broken driver clock."""
import unittest

from driver_recovery import timeline


class RecoveryTimeline(unittest.TestCase):
    def setUp(self):
        t = self.target = 20_000_000_000
        self.timers = {t: t-2_600_000, t+2_666_667: t+180_000}
        self.graph = {"pw-play": (19, 123)}
        self.clock = dict(type="clock", nsec=t, cycle=17, flags=0)
        self.follower = dict(type="follower", name="pw-play", id=19, status="triggered",
                             signal=t-2_651_000, awake=t-5_000_000, finish=t-4_900_000)
        self.driver = dict(type="driver", status="finished", signal=t-2_653_000, awake=t+17_000, finish=t+51_000)
        self.rows = [self.clock, dict(type="driver", status="triggered"), self.follower,
                     dict(self.follower, name="private label"), dict(type="info"),
                     dict(self.clock, flags=6), self.driver]

    def read(self, limit=64):
        return timeline(self.rows, self.graph, self.timers, self.target-3_000_000, self.target+8_000_000, limit)

    def test_timeline_excludes_stale_wake_and_identifiers(self):
        row, = self.read()
        self.assertEqual(row, dict(offset_ns=3_000_000, status="finished", start_ns=-2_653_000,
                                   ready_ns=17_000, finish_ns=51_000, log_minus_start_ns=53_000,
                                   next_log_minus_finish_ns=129_000,
                                   before={"pw-play": dict(status="triggered", signal_ns=-2_651_000)}))

    def test_follower_clocks_are_not_block_terminators(self):
        self.graph["test-output"] = (25, 151)
        self.rows[3:3] = [dict(type="followerClock"), dict(self.follower, id=25, name="test-output")]
        self.assertEqual(set(self.read()[0]["before"]), {"pw-play", "test-output"})

    def test_profiler_empty_end_marker(self):
        expected = self.read()
        self.rows.append({})
        self.assertEqual(self.read(), expected)

    def test_skip_unpaired_snapshot(self):
        for change in (dict(cycle=16), dict(nsec=self.target-1), dict(flags=2)):
            self.rows[0] = dict(self.clock, **change)
            self.assertNotIn("before", self.read()[-1])
        self.rows = self.rows[-2:]
        self.assertNotIn("before", self.read()[0])

    def test_absent_or_reversed_times_do_not_become_durations(self):
        for value in (0, self.target-10**9-1, self.target+60_000):
            self.driver["signal"] = value
            self.assertNotIn("ready_ns", self.read()[0])
        self.driver["signal"] = False
        with self.assertRaises(ValueError):
            self.read()

    def test_reject_mixed_identities(self):
        for change in (dict(id=20), dict(status="private label")):
            self.rows[2] = dict(self.follower, **change)
            with self.assertRaises(ValueError):
                self.read()
        self.rows[2:4] = [self.follower, self.follower]
        with self.assertRaises(ValueError):
            self.read()

    def test_bound_and_exclude_unknown_timer_edges(self):
        self.timers = {}
        self.rows.extend(self.rows[-2:])
        row, = self.read(limit=1)
        self.assertNotIn("log_minus_start_ns", row)
        self.assertNotIn("next_log_minus_finish_ns", row)
        self.assertEqual(len(self.read()), 2)
