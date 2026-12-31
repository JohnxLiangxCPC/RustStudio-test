import unittest

from driver_service import bracket, observe, recovery_reads
from lite_paired_schedule import Timeline


class DriverService(unittest.TestCase):
    def setUp(self):
        self.timeline = Timeline([(t, t+20, (t, wait, i), (t, 0, i)) for i, (t, wait) in enumerate(
            ((0, 0), (1000, 100), (2100, 300), (3000, 600), (4200, 900), (5000, 1100),
             (6300, 1300), (7100, 1500), (8100, 1700), (10000, 1700), (11000, 1700)))])
        self.trace = dict(absent=[], repeats=[dict(offset_ns=4000, copies=2, log_minus_target_ns=-3000,
                                                   next_log_minus_target_ns=3000)],
                          timeline=[dict(offset_ns=4000, ready_ns=1500)])

    def read(self):
        row, = observe(self.trace, self.timeline, 0, 10000)
        return row

    def test_log_uncertainty_signed_peak_and_first_tie(self):
        row = self.read()
        self.assertEqual(row["logs"]["server"], [1000, 1700])
        self.assertEqual(row["logs"]["capture"], [0, 0])
        self.assertEqual(row["logs"]["intervals"], 4)
        self.assertEqual(row["logs"]["peak"], dict(wait_ns=300, earliest_ns=-1900, latest_ns=-980))
        self.assertEqual(row["before_target"]["server"], [300, 900])
        self.assertEqual(row["after_target"]["server"], [400, 1100])
        self.assertEqual(row["to_ready"]["server"], [800, 1300])
        self.assertIsNone(row["from_ready"]["server"][0])
        self.assertNotIn("peak", row["from_ready"])

    def test_recovery_pairs_are_relative_and_keep_straddling_reads(self):
        events = [dict(offset_ns=3000, ready_ns=t) for t in (100, 600, 1010, 1020, -2999, 6100)]
        events.append(dict(offset_ns=200))
        readings = recovery_reads(dict(timeline=events), self.timeline, 1000, 10000)
        self.assertEqual([[r["index"] for r in pair] if pair else None for pair in readings],
                         [[3, 4], [4, 5], [4, 5, 6], [5, 6], [0, 1, 2], None, None])
        self.assertEqual(readings[1][0], dict(index=4, start_ns=3200, end_ns=3220,
                                               server_ns=900, capture_ns=0))
        self.assertEqual(readings[2][:2], readings[1])
        self.assertEqual(readings[2][1:], readings[3])
        self.assertIsNone(recovery_reads(dict(timeline=[dict(offset_ns=0, ready_ns=0)]),
                                         self.timeline, 0, 10000)[0])

    def test_missing_and_duplicate_ready_entries_cannot_be_used(self):
        self.trace["timeline"] *= 2
        self.assertNotIn("to_ready", self.read())
        self.trace["timeline"].clear()
        self.assertNotIn("ready_ns", self.read())
        self.trace["absent"] = [dict(offset_ns=500, copies=0, log_minus_target_ns=-400)]
        self.assertEqual(observe(self.trace, self.timeline, 0, 10000)[0], dict(offset_ns=500, copies=0))

    def test_overdue_overlapping_and_outside_windows(self):
        entry = self.trace["repeats"][0]
        for offset in (-999, 0, 1):
            entry["log_minus_target_ns"] = offset
            self.assertNotIn("before_target", self.read())
        entry["log_minus_target_ns"] = 2001
        self.assertIsNone(self.read()["logs"])
        entry["log_minus_target_ns"] = 3001
        with self.assertRaisesRegex(ValueError, "unordered"):
            self.read()
        self.assertIsNone(bracket(self.timeline, 0, 10000, 0, (-1, 0), (9000, 9000)))
        self.assertIsNone(bracket(self.timeline, 0, 10000, 0, (0, 0), (9000, 10001)))

    def test_zero_wait_requires_an_observed_pair(self):
        row = bracket(self.timeline, 0, 10020, 8100, (8100, 8100), (10020, 10020))
        self.assertEqual(row["server"], [0, 200])
        self.assertNotIn("peak", row)
