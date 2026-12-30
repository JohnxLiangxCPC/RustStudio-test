"""Exercise the independent encoder clock without capturing devices."""
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from encoder_activity import Reading, activity, bounds, compare, gap_ranges, process_clock, summary


class ActivityTests(unittest.TestCase):
    rows = [Reading(n*10, n*10+2, n*3) for n in range(16)]

    def test_invalid_sequence_is_not_sorted_or_clamped(self):
        self.assertEqual(summary(self.rows), dict(samples=16, span_ns=148, cpu_ns=45, max_unsampled_ns=8))
        for bad in ([], self.rows[:1], self.rows[::-1], [Reading(0, 2, 0), Reading(1, 3, 5)],
                    [Reading(0, 1, 8), Reading(2, 3, 7)], [Reading(1, 0, 0), Reading(2, 3, 1)]):
            with self.assertRaises(ValueError):
                summary(bad)

    def test_only_complete_reads_bound_each_side(self):
        self.assertEqual(bounds(self.rows, (35, 38), (65, 68)), dict(inner_ns=6, outer_ns=12, extra_ns=9))
        self.assertIsNone(bounds(self.rows, (1, 3), (65, 67)))
        self.assertIsNone(bounds(self.rows, (15, 18), (148, 151)))
        short = bounds(self.rows, (35, 38), (44, 47))
        self.assertIsNone(short["inner_ns"])
        self.assertEqual(short["outer_ns"], 6)
        flat = [r._replace(cpu=0) for r in self.rows]
        self.assertEqual(bounds(flat, (35, 38), (65, 68))["inner_ns"], 0)

    def test_final_event_wait_and_disjoint_shifted_windows(self):
        # Callback 109..112, minus 4 after the wait and 30 in the wait.
        d = dict(poll_ns=dict(wait=30, after=4), callback_cycle_ns=[109, 112])
        data = compare(self.rows, 0, d, 40)
        self.assertEqual(data["earlier"], bounds(self.rows, (35, 38), (65, 68)))
        self.assertEqual(data["wait"], bounds(self.rows, (75, 78), (105, 108)))
        self.assertEqual(data["later"], bounds(self.rows, (115, 118), (145, 148)))
        self.assertEqual(compare(self.rows, 0, d, 32), dict(wait=data["wait"]))
        for other in (dict(poll_ns=None), dict(callback_cycle_ns=None), dict(poll_ns=dict(wait=0))):
            self.assertIsNone(compare(self.rows, 0, d | other, 40))
        with self.assertRaises(ValueError):
            compare(self.rows, 0, d | dict(callback_cycle_ns=[4, 3]), 40)

    def test_same_phase_control_excludes_contact_on_either_tick(self):
        rows = [Reading(i*10**6, i*10**6+100, i*100) for i in range(900, 1101)]
        data = dict(poll_ns=dict(wait=5_000_000, after=0), callback_cycle_ns=[0, 40])

        def paired(spans):
            return compare(rows, 48000, data, 20_000_000, phase=80_000_000, gaps=spans)

        # The windows are [43920, 44160] and [51600, 51840] after rounding.
        clean = paired([(43900, 43919), (44161, 44165), (47744, 48000)])
        self.assertEqual(clean["prior_phase"]["inner_ns"], 300)
        self.assertEqual(clean["next_phase"], clean["prior_phase"])
        for overlap in ((43900, 43920), (44160, 44200), (44000, 44001), (43000, 45000)):
            result = paired([overlap])
            self.assertNotIn("prior_phase", result)
            self.assertEqual(result["next_phase"], clean["next_phase"])
            self.assertEqual(result["wait"], clean["wait"])
        self.assertNotIn("next_phase", paired([(51500, 51600)]))
        for pairs in [[(5, 5)], [(8, 7)], [(1, 5), (3, 6)], [(8, 10), (3, 6)]]:
            spans = gap_ranges(pairs)
            self.assertIsNone(spans)
            self.assertNotIn("prior_phase", paired(spans))
        self.assertEqual(gap_ranges([("1", "5"), ("5", "9")]), [(1, 5), (5, 9)])

    @patch("encoder_activity.gap_history", return_value=([("1", "48000")], 0))
    def test_track_order_and_no_host_timestamps(self, history):
        rows = [Reading(0, 1, 0), Reading(999_999_999, 10**9, 3), Reading(10**9+10, 10**9+12, 9),
                Reading(57*10**9, 57*10**9+1, 25)]
        gap = dict(dispatch=dict(poll_ns=dict(wait=15, after=3), callback_cycle_ns=[16, 17]))
        tracks = dict(system=dict(gaps=[gap]), microphone=dict(gaps=[dict(dispatch=dict(poll_ns=None))]))
        result = activity(rows, 25, "", tracks)
        self.assertEqual(result["shift_ns"], 20_000_000)
        self.assertEqual(result["phase_ns"], 80_000_000)
        self.assertEqual(activity(rows, 30, "", tracks)["phase_ns"], 66_666_667)
        self.assertEqual(result["system"][0]["wait"]["inner_ns"], 6)
        self.assertEqual(result["microphone"], [None])
        with self.assertRaises(ValueError):
            activity(rows[:-1], 25, "", tracks)
        tracks["microphone"]["gaps"].clear()
        with self.assertRaises(ValueError):
            activity(rows, 25, "", tracks)

    def test_clock_belongs_to_live_child(self):
        with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                              stdin=subprocess.PIPE) as child:
            clock = process_clock(child)
            self.assertGreaterEqual(time.clock_gettime_ns(clock), 0)
            child.communicate(timeout=5)
            with self.assertRaises(ValueError):
                process_clock(child)
