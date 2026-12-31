import unittest

from driver_service import observe, recovery_reads
from driver_service_report import recovery_edges
from driver_service_report import analyze, crossing, details, difference, read_interval, split_charge
from lite_paired_schedule import Timeline
from test_full_hd_repeat_report import with_timers


def measured():
    t = with_timers()
    t["driver_deadlines"]["timeline"] = [dict(offset_ns=5333433, ready_ns=1000500)]
    times = Timeline([(i*100000, i*100000+100, (i, 3100000 if i >= 34 else 0, i), (i, 0, i))
                      for i in range(100)])
    t["paired_workers"]["timer_charges"] = observe(t["driver_deadlines"], times, 0, 9000000)
    return t


class RecoveryEdges(unittest.TestCase):
    def setUp(self):
        rows = [(i*100, i*100+10, (1, 900+i*7, i), (0, 3+i, i)) for i in range(9)]
        self.times = Timeline(rows)
        self.entries = [dict(offset_ns=t, ready_ns=0, charge_ns=dict(server=7, capture=1))
                        for t in (120, 130, 140, 205, 290, 450)]
        self.entries[3]["charge_ns"] = dict(server=14, capture=2)
        self.paired = self.times.summary((20, 780))
        self.paired["recovery_reads"] = recovery_reads(dict(timeline=self.entries), self.times, 0, 800)

    def test_partial_overlap_and_equal_independent_waits(self):
        result = recovery_edges(self.entries, self.paired)
        self.assertEqual(result["observed_wait_ns"], dict(server=21, capture=3))
        self.assertEqual([(edge["left"], edge["entries"]) for edge in result["edges"]],
                         [(1, [0, 1, 2, 3]), (2, [3, 4]), (4, [5])])
        self.assertEqual(result["unobserved"], [])

    def test_missing_and_zero_are_distinct(self):
        unknown = dict(offset_ns=12, ready_ns=None, charge_ns=None)
        blank = recovery_edges([unknown], self.paired | dict(recovery_reads=[None]))
        self.assertIsNone(blank["observed_wait_ns"])
        self.assertEqual(blank["unobserved"], [0])
        rows = Timeline([(i*100, i*100+5, (0, 3, i), (0, 4, i)) for i in range(4)])
        data = rows.summary((30, 280))
        entry = dict(offset_ns=120, ready_ns=0, charge_ns=None)
        data["recovery_reads"] = recovery_reads(dict(timeline=[entry]), rows, 0, 300)
        result = recovery_edges([entry], data)
        self.assertEqual(result["observed_wait_ns"], dict(server=0, capture=0))

    def test_invalid_order_time_identity_and_counter(self):
        from copy import deepcopy
        for pos, side, patch in [(0, 0, dict(server_ns=6)), (3, 1, dict(index=7)),
                                 (5, 0, dict(end_ns=451)), (5, 0, dict(server_ns=2)),
                                 (5, 1, dict(capture_ns=30)), (5, 1, dict(index=True))]:
            paired = deepcopy(self.paired)
            paired["recovery_reads"][pos][side].update(patch)
            with self.assertRaises(ValueError):
                recovery_edges(self.entries, paired)
        self.entries[3]["charge_ns"]["capture"] = 1
        with self.assertRaisesRegex(ValueError, "split disagree"):
            recovery_edges(self.entries, self.paired)
        with self.assertRaises(ValueError):
            recovery_edges(self.entries[:-1], self.paired)


class ServiceReport(unittest.TestCase):
    def test_partial_counter_bounds_do_not_invent_missing_values(self):
        self.assertEqual(difference([400, 500], [100, 200]), [200, 400])
        self.assertEqual(difference([400, 500], [100, 450]), [0, 400])
        self.assertEqual(difference([400, 500], [None, 200]), [200, None])
        self.assertEqual(difference([None, 500], [100, None]), [None, 400])
        for first in ([410, 450], [400, 510]):
            with self.assertRaisesRegex(ValueError, "prefix"):
                difference([400, 500], first)

    def test_crossing_encloses_actual_counter_and_read_times(self):
        from full_hd_schedule import interval
        # Exercise endpoints between, on and inside reads. The wait can
        # grow by more than the elapsed time between adjacent samples.
        rows = [(j*100, j*100+11, (0, (j//3)*8000, j), (0, j*10, j)) for j in range(30)]
        timeline = Timeline(rows)
        for start in (100, 105, 111, 151):
            for target in range(500, 1800, 7):
                end = 2607
                samples = dict(initial=interval(timeline, 0, 3000, start, target, 128),
                               whole=interval(timeline, 0, 3000, start, end, 128))
                r = crossing(samples, target-start, end-start)
                before = max(i for i, item in enumerate(rows) if item[1] <= target)
                after = min(i for i, item in enumerate(rows) if item[0] >= target)
                self.assertLessEqual(r["relative_ns"][0], rows[before][0]-target)
                self.assertGreaterEqual(r["relative_ns"][1], rows[after][1]-target)
                for index, key in enumerate(("server", "capture"), 2):
                    actual = rows[after][index][1]-rows[before][index][1]
                    self.assertLessEqual(r[key][0], actual)
                    self.assertGreaterEqual(r[key][1], actual)

    def test_incomplete_crossing_is_unknown_and_invalid_span_rejected(self):
        t = measured()
        row, = analyze(t)["windows"]
        self.assertIsNone(row["crossing"])
        data = t["paired_workers"]["repeats"][0]
        from full_hd_schedule import interval
        timeline = Timeline([(i*100000, i*100000+100, (i, 0, i), (i, 0, i)) for i in range(100)])
        for key, end in (("initial", 5333433), ("whole", 8000100)):
            data[key] = interval(timeline, 0, 9000000, 100, end, 128)
        self.assertEqual(analyze(t)["windows"][0]["crossing"]["server"], [0, 0])
        data["initial"]["inner"]["span_ns"][1] = 5333334
        with self.assertRaisesRegex(ValueError, "bracket"):
            analyze(t)

    def test_older_report_has_no_per_request_claim(self):
        result = analyze(with_timers())
        self.assertFalse(result["observed"])
        row, = result["windows"]
        self.assertEqual(row["waits"]["server"]["remaining"], [None, None])
        self.assertEqual(row["overlap"], dict(system="exact", microphone="partial"))
        self.assertNotIn("requests", row)

    def test_measured_peak_is_relative_to_missing_deadline(self):
        result = analyze(measured())
        self.assertFalse(result["continuous_clock"])
        a, b = result["windows"][0]["requests"]
        self.assertEqual(a["logs"]["server"], [3100000, 3100000])
        self.assertEqual(a["logs"]["peak"]["earliest_ns"], 3300000-2666766)
        self.assertEqual(a["before_target"]["server"], [0, 0])
        self.assertEqual(a["after_target"]["server"], [3100000, 3100000])
        self.assertNotIn("before_target", b)
        self.assertNotIn("ready_ns", b)

    def test_ready_is_not_a_surrogate_for_an_overdue_target(self):
        t = measured()
        trace = t["driver_deadlines"]
        trace["timeline"] = [dict(offset_ns=2666766, ready_ns=500000)]
        times = Timeline([(i*100000, i*100000+100, (i, 0, i), (i, 0, i)) for i in range(100)])
        rows = t["paired_workers"]["timer_charges"] = observe(trace, times, 0, 9000000)
        self.assertEqual(details(trace, t["paired_workers"])[2666766]["from_ready"]["server"], [0, 0])
        rows[0]["ready_ns"] += 1
        with self.assertRaisesRegex(ValueError, "entry time"):
            analyze(t)

    def test_crossing_charge_matches_known_reads_despite_truncated_log_times(self):
        rows = [(j*1000, j*1000+50, (0, 100000*(j//3), j), (0, 7*j, j)) for j in range(14)]
        times = Timeline(rows)
        for t in range(2100, 10001, 37):
            entry = dict(offset_ns=t, copies=0, log_minus_target_ns=1000-t, next_log_minus_target_ns=11000-t)
            trace = dict(repeats=[], absent=[entry], timer_only=1, repeat_groups=0)
            data = dict(timer_charges=observe(trace, times, 0, 13000))
            entry = details(trace, data)[t]
            left = max(i for i, x in enumerate(rows) if x[1] <= t)
            right = min(i for i, x in enumerate(rows) if x[0] >= t)
            for i, worker in enumerate(("server", "capture"), 2):
                self.assertEqual(entry["target_charge_ns"][worker], rows[right][i][1]-rows[left][i][1])
            self.assertNotIn("target_charge_ns", data["timer_charges"][0])

    def test_split_requires_consistent_inner_and_outer_results(self):
        def sample(a, b):
            return dict(server=[a, b], capture=[0, 0])

        self.assertEqual(split_charge(sample(90, 130), sample(30, 70), sample(40, 80))["server"], 20)
        self.assertEqual(split_charge(sample(90, 130), sample(None, 70), sample(40, 80))["server"], 20)
        self.assertEqual(split_charge(sample(90, 130), sample(30, None), sample(40, 80))["server"], 20)
        self.assertIsNone(split_charge(sample(90, 130), sample(30, None), sample(None, 80)))
        with self.assertRaisesRegex(ValueError, "charges disagree"):
            split_charge(sample(90, 130), sample(30, 71), sample(40, 80))

    def test_reject_missing_displaced_or_impossible_bounds(self):
        for patch in (dict(copies=1), dict(offset_ns=1337), dict(from_ready={}), dict(before_target={})):
            t = measured()
            t["paired_workers"]["timer_charges"][0].update(patch)
            with self.assertRaises((KeyError, ValueError)):
                analyze(t)
        t = measured()
        t["paired_workers"]["timer_charges"].reverse()
        with self.assertRaises(ValueError):
            analyze(t)
        for change in (dict(intervals=0), dict(server=[2000, 1000]), dict(peak=None),
                       dict(capture=[None, 0]), dict(server=[0, 0])):
            data = measured()["paired_workers"]["timer_charges"][0]["logs"]
            with self.assertRaises(ValueError):
                read_interval(data | change, -2500000, 3666667)

    def test_reject_excess_inner_or_insufficient_outer_splits(self):
        for change in ([3100001, 3100001], [100000, 100000]):
            t = measured()
            row = t["paired_workers"]["timer_charges"][0]["after_target"]
            row["server"] = change
            row["peak"]["wait_ns"] = change[0]
            with self.assertRaisesRegex(ValueError, "split disagrees"):
                analyze(t)

    def test_unique_recovery_is_observed_even_without_a_repeated_clock(self):
        import test_driver_deadlines
        from driver_deadlines import inspect

        example = test_driver_deadlines.DriverTimers()
        example.fixture(9)
        example.clocks[4]["flags"] = 2
        rows = []
        for clock in example.clocks:
            t = clock["nsec"]
            rows.extend((clock, dict(type="driver", id=42, status="finished", signal=t-100_000,
                                     awake=t+50_000, finish=t+60_000)))
        start, end = example.times[0], example.times[-1]
        trace = inspect(example.lines, rows, 42, start, end, graph={})
        target = example.times[4]
        timeline = Timeline([(t, t+100, (0, 3000000 if t > target+50000 else 0, i), (0, 0, i))
                             for i, t in enumerate(range(start, end, 20000))])
        paired = dict(timer_charges=observe(trace, timeline, start, end))
        take = dict(stage="complete", driver_deadlines=trace, paired_workers=paired)
        r = analyze(take)
        self.assertEqual(r["windows"], [])
        self.assertEqual(r["entries"], [dict(offset_ns=target-start, ready_ns=50000,
                                              charge_ns=dict(server=3000000, capture=0))])
        self.assertEqual(r["singletons"][0]["target_charge_ns"]["server"], 0)
        single, = trace["single_recoveries"]
        for change in (dict(copies=2), dict(events=[]), dict(offset_ns=0)):
            trace["single_recoveries"] = [single | change]
            with self.assertRaises(ValueError):
                analyze(take)
        trace["single_recoveries"] = []
        with self.assertRaisesRegex(ValueError, "missing singleton"):
            analyze(take)
        # Older archives still list the event but cannot recover its measurement.
        del trace["single_recoveries"]
        paired["timer_charges"] = []
        older = analyze(take)
        self.assertIsNone(older["entries"][0]["charge_ns"])
        self.assertNotIn("singletons", older)

    def test_no_anomalies_on_continuous_clock(self):
        trace = dict(absent=[], repeats=[], repeat_groups=0, duplicate_rows=0, timer_only=0, profiler_only=0)
        report = dict(stage="complete", driver_deadlines=trace, paired_workers=dict(timer_charges=[]))
        self.assertEqual(analyze(report), dict(continuous_clock=True, observed=True, windows=[]))
        trace["profiler_only"] = 1
        with self.assertRaisesRegex(ValueError, "continuous"):
            analyze(report)
