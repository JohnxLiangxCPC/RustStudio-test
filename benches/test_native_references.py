import unittest

from native_cycle_report import check_cycles
from native_priority import references
from native_priority_report import compare, compare_references
from pipewire_retry_recording import trial
from test_native_priority_report import sample


def reference(plan):
    row = sample(plan)
    empty = dict(system=0, microphone=0, both=0, any_missing=0)
    row["peak_work"].update(before=empty, after=empty)
    row["residence"]["stages_ms"] = dict(video=33, audio=4, output=1)
    row.update(window_stages_ms=dict(video=68, audio=6, output=3), finalization=None,
               slowest=dict(index=3, work_ms=38, stages_ms=dict(video=33, audio=4, output=1)),
               capture=dict(system=[], microphone=[]), pause=None)
    flat = dict(observations=8, measured=7, p50_ns=1, p95_ns=5, peak_ns=5)
    row["cycles"] = {k: dict(cycles=10, flat=flat, events=[]) for k in row["capture"]}
    if plan["reference_ms"]:
        row["pause"] = dict(request_ms=55, observed_ns=55_000_001, confirmation_ns=100)
        row["xruns"][0] = 2
        row["cycles"]["system"]["events"].append(
            dict(start=4, end=5, delta=2, relation="outside", signal="previous", state="ordered",
                 wake_ns=0, before=[3, 3], after=[6, 5]))
    return row


class ReferenceTests(unittest.TestCase):
    def test_reverse_references_cannot_become_ordinary_trials(self):
        for fps in (30, 60):
            rows = [reference(p) for p in references(fps)]
            pairs = compare_references(rows, fps)
            self.assertEqual([r["xrun_deltas"] for r in pairs], [[2, 0], [2, 0]])
            self.assertEqual(pairs[0]["paused"], 2 if fps == 30 else 1)
            with self.assertRaisesRegex(ValueError, "priority trial"):
                compare(rows, fps)
            with self.assertRaises(ValueError):
                compare_references(rows[::-1], fps)
            rows[pairs[0]["paused"]-1]["pause"]["observed_ns"] = 54_999_999
            with self.assertRaisesRegex(ValueError, "observed recorder pause"):
                compare_references(rows, fps)

    def test_no_pause_at_other_priorities_or_unsupported_periods(self):
        for level, period, ms in ((5, 128, 55), (0, 256, 55), (0, 512, True), (0, 512, 95)):
            with self.assertRaisesRegex(ValueError, "pause reference"):
                trial(None, None, 60, dict(worker_nice=0, reference_ms=ms),
                      profile=True, standalone=True, native_priority=(level, period))

    def test_reject_unobserved_wakes_wrong_counts_and_unrelated_controls(self):
        for change in (dict(signal="early"), dict(wake_ns=False), dict(end=6), dict(delta=3),
                       dict(before=[6, 0]), dict(after=[10, 5]), dict(relation="unpaired"),
                       dict(relation="inside", gap=0, mixer_loss=True)):
            row = reference(references(30)[1])
            row["cycles"]["system"]["events"][0].update(change)
            with self.assertRaises(ValueError):
                check_cycles(row)

    def test_unmeasured_wake_and_missing_pair_remain_unknown(self):
        rows = [reference(p) for p in references(30)]
        rows[1]["cycles"]["system"]["events"][0].update(signal="repeated", wake_ns=None)
        rows[-1] = dict(references(30)[-1], stage="profile", error="ValueError", reason="invalid clock")
        pairs = compare_references(rows, 30)
        self.assertEqual(pairs[1], dict(period=128, control=4, paused=3, failed=[4]))

    def test_wake_comparisons_require_both_controls_and_count_increments_once(self):
        from native_cycle_report import wake_summary
        row = reference(references(30)[1])
        event = row["cycles"]["system"]["events"][0]
        for wake, after, paired, higher in [(0, [6, 5], 1, 0), (5, [6, 5], 1, 0),
                                            (6, [6, 5], 1, 1), (6, None, 0, 0)]:
            event.update(wake_ns=wake, after=after)
            check_cycles(row)
            item, = wake_summary([row])
            self.assertEqual(item["system"]["groups"]["outside"],
                             dict(changes=1, increments=2, measured=1, paired=paired,
                                  peak_ns=wake, above_both=higher))
            self.assertEqual(item["microphone"]["groups"], {})

    def test_failed_and_unobserved_wakes_do_not_supply_zeroes(self):
        from native_cycle_report import wake_summary
        row = reference(references(30)[1])
        row["cycles"]["system"]["events"] = [dict(start=2, end=5, delta=2, relation="unpaired")]
        check_cycles(row)
        failed, measured = wake_summary([dict(references(30)[0], error="ValueError"), row])
        self.assertNotIn("system", failed)
        self.assertIsNone(measured["system"]["groups"]["unpaired"]["peak_ns"])
        del row["cycles"]
        with self.assertRaisesRegex(ValueError, "predates"):
            wake_summary([row])


class ReturnTests(unittest.TestCase):
    def setUp(self):
        self.events = [dict(start=i-1, end=i, relation="inside", gap=1, mixer_loss=True,
                            delta=2 if i == 4 else 1, before=[2, 20] if i == 4 else None)
                       for i in range(4, 9)]
        self.events.append(dict(start=8, end=9, relation="following", gap=1, mixer_loss=True,
                                delta=6, before=None, after=[10, 10], wake_ns=21))
        self.runs = [dict(index=1, xrun_delta=6, status="unique", aligned=True)]

    def compare(self):
        from native_cycle_report import return_comparisons
        return return_comparisons(self.events, self.runs)

    def test_long_run_keeps_individual_observations_intact(self):
        result, = self.compare()
        self.assertEqual(result, dict(gap=1, first=4, returned=9, before=[2, 20],
                                      after=[10, 10], wake_ns=21, above_both=True))
        self.assertIsNone(self.events[-1]["before"])
        self.events[-1]["wake_ns"] = 20
        self.assertFalse(self.compare()[0]["above_both"])

    def test_one_sided_control_and_unmeasured_return_are_unknown(self):
        for index, key in ((0, "before"), (-1, "after"), (-1, "wake_ns")):
            event = self.events[index]
            original, event[key] = event[key], None
            self.assertIsNone(self.compare()[0]["above_both"])
            event[key] = original

    def test_no_bridging_across_disjoint_or_unverified_increases(self):
        for key, value in (("start", 0), ("relation", "ambiguous"), ("gap", 2), ("delta", 3)):
            original, self.events[2][key] = self.events[2][key], value
            self.assertEqual(self.compare(), [])
            self.events[2][key] = original
        self.runs[0]["xrun_delta"] = None
        self.assertEqual(self.compare(), [])
