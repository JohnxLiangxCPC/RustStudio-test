"""Synthetic counter examples for the isolated priority comparison."""
from copy import deepcopy
import unittest

from encoder_priority_report import PHASES, TRACKS, compare
from probe_pressure_placement import priority_cases


def sample(plan):
    slot = (plan["attempt"] - 1) // plan["placement_block_size"]
    row = {key: plan[key] for key in ("attempt", "mode", "pressure_quantum", "worker_nice")}
    row.update(worker_slot=slot, encoder_slot=None, exit=0, calibration="regular", stage="complete",
               peak_change=0, missing=dict(system=0, microphone=0, both=0), any_missing=0,
               worker=dict(inner_ns=100, outer_ns=101, cpu_ns=5, wait_ns=0, slices=4),
               worker_xruns=dict.fromkeys(TRACKS, 0), probe_xruns=dict.fromkeys(TRACKS, 0),
               xrun_intervals={t: {k: dict(xruns=0, unpaired=0) for k in PHASES} for t in TRACKS})
    if "encoder_nice" in plan:
        row.update(encoder_slot=slot, encoder_nice=plan["encoder_nice"], encoded_frames=40,
                   encoder=dict(inner_ns=90, outer_ns=95, cpu_ns=80, threads=2, active=1))
    return row


class Report(unittest.TestCase):
    def setUp(self):
        self.rows = list(map(sample, priority_cases()))

    def test_signed_changes_follow_matching_slot_and_period(self):
        base = self.rows[1]
        base["worker"]["wait_ns"] = 10
        base["probe_xruns"]["system"] = 3
        base["xrun_intervals"]["system"]["exit"].update(xruns=3, unpaired=2)
        base.update(missing=dict(system=100, microphone=80, both=60), any_missing=120,
                    stage="trace-limit", omitted_shared=[10, 20, 30], exit=1, calibration="rejected")
        del base["peak_change"]
        self.rows[2]["encoded_frames"] -= 2
        self.rows[3]["encoded_frames"] += 3
        report = compare(self.rows)
        self.assertEqual(len(report["pairs"]), 6)
        changes = report["pairs"][0]["change"]
        self.assertEqual(changes["10"], dict(wait_ns=-10, probe_xruns=[-3, 0], any_missing=-120, encoded_frames=-2))
        self.assertEqual(changes["19"]["encoded_frames"], 3)
        self.assertEqual(report["pairs"][-1]["change"]["10"]["any_missing"], 0)
        total = report["totals"]["0"]
        self.assertEqual([total[k] for k in ("rejected", "limited", "affected")], [1, 1, 1])
        self.assertEqual(total["worker_xruns"], [0, 0])
        self.assertIsNone(report["totals"]["idle"]["encoded_frames"])

    def test_reject_reordered_missing_and_repeated_rows(self):
        for rows in (self.rows[:-1], self.rows + [self.rows[0]], self.rows[::-1], [self.rows[0]]*24):
            with self.assertRaises(ValueError):
                compare(rows)

    def test_reject_false_controls_and_unverified_counters(self):
        for index, patch in [(0, dict(encoder_nice=0)), (1, dict(encoder_slot=1)), (1, dict(encoder_nice=False)),
                             (1, dict(encoded_frames=0)), (1, dict(peak_change=False)), (1, dict(exit=1)),
                             (1, dict(omitted_shared=[])), (2, dict(any_missing=5)), (2, dict(error="failed"))]:
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                rows = self.rows.copy()
                rows[index] = dict(rows[index], **patch)
                compare(rows)
        for row in self.rows[:12]:
            if row["mode"] == "idle":
                row.update(exit=1, calibration="rejected")
                del row["peak_change"]
        with self.assertRaisesRegex(ValueError, "control"):
            compare(self.rows)

    def test_reject_impossible_counters_and_omitted_losses(self):
        for field, patch in [("worker", dict(wait_ns=-1)), ("encoder", dict(outer_ns=110)),
                             ("worker_xruns", dict(system=1)), ("probe_xruns", dict(microphone=1))]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                rows = deepcopy(self.rows)
                rows[1][field].update(patch)
                compare(rows)
        self.rows[1].update(stage="trace-limit", omitted_shared=[0, 0, 1])
        del self.rows[1]["peak_change"]
        with self.assertRaisesRegex(ValueError, "omitted"):
            compare(self.rows)
