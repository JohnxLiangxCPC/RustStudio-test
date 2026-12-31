import unittest

from driver_service import observe
from driver_service_report import analyze, details, difference, read_interval
from lite_paired_schedule import Timeline
from test_full_hd_repeat_report import with_timers


def measured():
    t = with_timers()
    t["driver_deadlines"]["timeline"] = [dict(offset_ns=5333433, ready_ns=1000500)]
    times = Timeline([(i*100000, i*100000+100, (i, 3100000 if i >= 34 else 0, i), (i, 0, i))
                      for i in range(100)])
    t["paired_workers"]["timer_charges"] = observe(t["driver_deadlines"], times, 0, 9000000)
    return t


class ServiceReport(unittest.TestCase):
    def test_partial_counter_bounds_do_not_invent_missing_values(self):
        self.assertEqual(difference([400, 500], [100, 200]), [200, 400])
        self.assertEqual(difference([400, 500], [100, 450]), [0, 400])
        self.assertEqual(difference([400, 500], [None, 200]), [200, None])
        self.assertEqual(difference([None, 500], [100, None]), [None, 400])
        for first in ([410, 450], [400, 510]):
            with self.assertRaisesRegex(ValueError, "prefix"):
                difference([400, 500], first)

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

    def test_no_anomalies_on_continuous_clock(self):
        trace = dict(absent=[], repeats=[], repeat_groups=0, duplicate_rows=0, timer_only=0, profiler_only=0)
        report = dict(stage="complete", driver_deadlines=trace, paired_workers=dict(timer_charges=[]))
        self.assertEqual(analyze(report), dict(continuous_clock=True, observed=True, windows=[]))
        trace["profiler_only"] = 1
        with self.assertRaisesRegex(ValueError, "continuous"):
            analyze(report)
