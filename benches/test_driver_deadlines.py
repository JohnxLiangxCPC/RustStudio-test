"""Check the independent monotonic timer evidence for a short-period driver."""
import unittest

from driver_deadlines import LIMIT, WRAP, inspect, logging_env


class DriverTimers(unittest.TestCase):
    def setUp(self):
        self.fixture(9)

    def fixture(self, length):
        self.times = [WRAP+(i-2)*8_000_000//3 for i in range(length)]
        self.clocks = [dict(type="clock", nsec=t, id=42, duration=128, rate="1/48000", flags=0, cycle=8) for t in self.times]
        self.lines = [self.line(t, t-2_500_000) for t in self.times]

    @staticmethod
    def line(target, logged):
        s, us = divmod(logged % WRAP // 1000, 1_000_000)
        return (f"[T][{s:05}.{us:06}] spa.driver   | [   node-driver.c:  157 set_timeout()] "
                f"set timeout {target}\n")

    def report(self, **kw):
        records = []
        for row in self.clocks:
            records.extend((row, dict(type="driver", id=42, status=row.get("status", "finished"))))
        return inspect(self.lines, records, 42, self.times[0], self.times[-1], **kw)

    def test_monotonic_wrap_and_truncation(self):
        self.lines.insert(0, self.line(0, 0))
        self.lines.append("unrelated output")
        self.lines[-2] = self.line(self.times[-1], self.times[-1])
        self.lines[-3] = self.line(self.times[-2], self.times[-2])
        r = self.report()
        self.assertEqual((r["requests"], r["uncertain"], r["overdue"]), (9, 1, 1))
        self.assertEqual(r["max_log_minus_target_ns"], 0)

    def test_repeated_profiler_time_keeps_missing_deadline(self):
        self.clocks[2] = self.clocks[3]
        r = self.report()
        self.assertEqual((r["timer_only"], r["profiler_only"], r["duplicate_rows"]), (1, 0, 1))
        self.assertEqual(r["absent"][0]["copies"], 0)
        repeat, = r["repeats"]
        self.assertEqual((repeat["copies"], repeat["previous_copies"]), (2, 0))
        self.assertEqual(repeat["next_log_minus_target_ns"], 166334)
        self.assertNotIn(str(WRAP), str(r))

    def test_recovery_is_independent_of_timestamp_and_status(self):
        self.clocks[2] = dict(self.clocks[3], status="triggered")
        self.clocks[3]["flags"] = 6
        self.clocks[4]["flags"] = 2
        self.clocks[5]["flags"] = 4
        result = self.report()
        self.assertEqual(result["recovery"], dict(flagged=2, on_repeated_time=1, triggered_then_recovered=1,
                                                  flagged_status=dict(finished=2)))
        self.assertEqual(result["repeats"][0]["events"],
                         [dict(recover=False, status="triggered", cycle_delta=0),
                          dict(recover=True, status="finished", cycle_delta=0)])
        self.clocks[3]["cycle"] += 1
        self.assertEqual(self.report()["recovery"]["triggered_then_recovered"], 0)

    def test_invalid_driver_recovery_block(self):
        self.clocks[4]["flags"] = True
        with self.assertRaises(ValueError):
            self.report()
        with self.assertRaisesRegex(ValueError, "missing driver block"):
            inspect(self.lines, self.clocks, 42, self.times[0], self.times[-1])

    def test_unknown_stamp_is_not_rounded_to_match(self):
        self.clocks[2]["nsec"] += 1
        r = self.report()
        self.assertEqual((r["profiler_only"], r["timer_only"]), (1, 1))

    def test_bounded_details(self):
        self.fixture(2*LIMIT+2)
        self.clocks[::2] = self.clocks[1::2]
        r = self.report()
        self.assertEqual((len(r["absent"]), len(r["repeats"]), r["repeat_groups"]), (LIMIT, LIMIT, LIMIT+1))

    def test_confirmed_hold(self):
        for i in (3, 4):
            self.lines[i] = self.line(self.times[i], WRAP+5_500_000)
        r = self.report(pause=dict(offset_ns=5_000_000, observed_ns=5_800_000))
        self.assertEqual(r["overdue"], 2)
        p = r["pause"]
        self.assertEqual((p["targets"], p["logged_before"], p["logged_after"], p["logged_during"]), (3, 1, 2, 0))
        with self.assertRaises(ValueError):
            self.report(pause=dict(offset_ns=1, observed_ns=10))

    def test_incomplete_reordered_or_damaged_logs(self):
        lines = self.lines
        for self.lines in (lines[2:], lines[:-2], lines[:3]+lines[4:], lines[:2]+lines[1:],
                           lines[::-1], [lines[0].replace("[T]", "[D]")]+lines[1:],
                           lines[:3]+[self.line(self.times[3], WRAP-5_000_000)]+lines[4:]):
            with self.assertRaises(ValueError):
                self.report()

    def test_wrong_graph_or_incomplete_profile(self):
        for field, value in (("id", 4), ("rate", "1/44100"), ("duration", 256), ("nsec", self.times[0])):
            original = self.clocks[4][field]
            self.clocks[4][field] = value
            with self.assertRaises(ValueError):
                self.report()
            self.clocks[4][field] = original
        self.clocks = self.clocks[3:]
        with self.assertRaises(ValueError):
            self.report()

    def test_logging_is_private(self):
        parent = dict(PIPEWIRE_LOG="elsewhere", PIPEWIRE_DEBUG="2")
        env = logging_env(parent, trace_nodes=True)
        self.assertNotIn("PIPEWIRE_LOG", env)
        self.assertEqual(parent["PIPEWIRE_DEBUG"], "2")
        self.assertEqual(env["PIPEWIRE_DEBUG"], "1,spa.driver:5,pw.node:4")
        self.assertEqual(env["PIPEWIRE_LOG_TIMESTAMP"], "monotonic")
