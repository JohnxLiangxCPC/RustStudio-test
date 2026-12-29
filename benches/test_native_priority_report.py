import unittest

from native_priority import cases
from native_priority_report import compare, validate


def sample(plan):
    fps = plan["fps"]
    zero = dict(system=0, microphone=0, both=0, any_missing=0)
    return dict(plan, **zero, stage="complete", verified_pictures=fps * 2 + fps // 30,
                repeats=2, over=0, over_budget=1, measured_ns=620000000, capture_wait_ns=140000,
                encoder_wait_ns=None, work_ms=77, peak_ms=8, xruns=[0, 0],
                weak={k: [[0, 0], [0, 0]] for k in ("independent", "continuous")},
                peak_work=dict(zero, first=0, last=11, start=0, end=12 * (48000 // fps)),
                residence=dict(peak_ms=40, queue_ms=2, work_ms=38, index=3, over_100_ms=0),
                p95_ms=dict(residence=25.1))


class NativeReport(unittest.TestCase):
    def detailed(self):
        row = sample(cases(60)[0])
        row["peak_work"].update(before=dict(system=0, microphone=0, both=0, any_missing=0),
                                after=dict(system=3, microphone=1, both=1, any_missing=3))
        row.update(system=3, microphone=1, both=1, any_missing=3,
                   window_stages_ms=dict(video=68, audio=6, output=3),
                   finalization=dict(segment=3, total_ms=80, trailer_ms=1, sync_ms=79, publication_ms=0),
                   slowest=dict(index=3, work_ms=38, stages_ms=dict(video=33, audio=4, output=1)))
        row["residence"]["stages_ms"] = dict(row["slowest"]["stages_ms"])
        return row

    def test_all_three_regions_must_reconstruct_each_input(self):
        row = self.detailed()
        validate(row)
        row["peak_work"]["after"].update(system=1, microphone=3)
        with self.assertRaisesRegex(ValueError, "mixer partition"):
            validate(row)
        del row["peak_work"]["before"]
        with self.assertRaisesRegex(ValueError, "partial recording"):
            validate(row)

    def test_reject_different_stages_for_same_frame_and_impossible_components(self):
        for key, change in (("finalization", dict(total_ms=81)), ("finalization", dict(segment=4)),
                            ("window_stages_ms", dict(video=73, audio=1)),
                            ("slowest", dict(stages_ms=dict(video=34, audio=3, output=1))),
                            ("residence", dict(stages_ms=dict(video=float("nan"), audio=4, output=1)))):
            row = self.detailed()
            row[key].update(change)
            with self.assertRaises(ValueError):
                validate(row)

    def test_reversed_trials_retain_signs_at_both_rates(self):
        for fps in (30, 60):
            rows = [sample(p) for p in cases(fps)]
            for row in rows:
                if row["nice"] == 0:
                    row.update(system=30, microphone=20, both=10, any_missing=40, xruns=[1, 3])
                    row["peak_work"].update(system=10, microphone=5, both=5, any_missing=10)
                    row["p95_ms"]["residence"] = 29.3
            pairs = compare(rows, fps)
            self.assertEqual(len(pairs), 6)
            for pair in pairs:
                change = pair["nice5_minus_0"]
                self.assertEqual((change["any_missing"], change["peak_work_missing"]), (-40, -10))
                self.assertEqual(change["xruns"], [-1, -3])
                self.assertEqual(change["p95_residence_ms"], -4.2)

    def test_no_pairing_across_a_failure_or_missing_attempt(self):
        rows = [sample(p) for p in cases(60)]
        rows[1] = dict(cases(60)[1], stage="finish", error="RuntimeError", reason="recorder failed")
        pairs = compare(rows, 60)
        self.assertEqual(pairs[0], dict(period=512, numbers=[1, 2], failed=[2]))
        self.assertEqual(pairs[1]["numbers"], [3, 4])
        for altered in (rows[1:], rows[::-1], rows + rows[:1]):
            with self.assertRaises(ValueError):
                compare(altered, 60)
        rows[1]["any_missing"] = 0
        with self.assertRaisesRegex(ValueError, "contradictory"):
            compare(rows, 60)

    def test_peak_complement_checks_exclusive_frames_and_intact_positions(self):
        row = sample(cases(30)[0])
        row.update(system=90, microphone=90, both=90, any_missing=90)
        row["peak_work"].update(system=10, any_missing=10)
        with self.assertRaisesRegex(ValueError, "rest of the take"):
            validate(row)
        row.update(system=90000, microphone=0, both=0, any_missing=90000)
        with self.assertRaisesRegex(ValueError, "rest of the take"):
            validate(row)

    def test_reject_rate_confusion_mismatched_queue_and_false_zero(self):
        for key, changes in [("peak_work", dict(end=19200)), ("residence", dict(work_ms=31)),
                             ("p95_ms", dict(residence=float("nan")))]:
            row = sample(cases(60)[0])
            row[key].update(changes)
            with self.assertRaises(ValueError):
                validate(row)
        for change in (dict(encoder_wait_ns=False), dict(verified_pictures=121), dict(xruns=[0])):
            with self.assertRaises(ValueError):
                validate(dict(sample(cases(60)[0]), **change))
