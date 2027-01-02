import unittest

from fixture_load import contrast, distance, review
from test_fixture_cadence import workload


def sample(fps=30):
    take = workload(fps)
    phase_ns = round(2*10**9/fps)
    take.update(encoder_activity=dict(phase_ns=phase_ns), paired_workers=dict(sampler=dict(delay_us=1000)))
    take["paired_workers"]["packets"] = {n: [None, None] for n in ("system", "microphone")}
    for name in ("system", "microphone"):
        window = take["cycles"][name]["gaps"][0]["return_window"]
        window["returning"]["delta"] = 1
        window["following"] = dict(delta=1)

    def window(offset, cpu, wait):
        return dict(offset_ns=10**9+offset, span_ns=5333333, encoder=dict(inner_ns=cpu, outer_ns=cpu+3),
                    workers=dict(capture=dict(wait_ns=wait), server=dict(wait_ns=[0, 0])))

    ones = dict(system=1, microphone=1)
    gap = window(0, 100, [0, 1])
    phase = dict(shift=750//fps, gap=gap, before=window(-phase_ns, 81, [10, 11]),
                 after=window(phase_ns, 96, [12, 20]))
    take["one_packet"] = [dict(start=1000, offset_ns=10**9, indices=dict(system=0, microphone=0),
                               frames=128, matched=True, encoder_phase=phase, whole=gap["workers"],
                               xruns=ones, returning=ones.copy(), following=ones.copy()),
                          dict(start=10600, matched=False)]
    return take


class PhaseControls(unittest.TestCase):
    def test_counter_bounds_keep_uncertain_charges(self):
        self.assertEqual(contrast([5, 30], [0, 5], [0, 0]), "unresolved")
        self.assertEqual(contrast([None, 1], [2, None], [3, 5]), "lower")
        self.assertEqual(contrast([20, 25], [None, None], [1, 2]), "unknown")
        for bad in ([2, 1], [-1, 0], [False, 0], [None, -1]):
            with self.assertRaises(ValueError):
                contrast([0, 0], [None, None], bad)

    def test_matching_intervals_and_unmatched_loss(self):
        for fps in (25, 30):
            r = review(sample(fps))
            self.assertEqual([r[k] for k in ("shared", "matched", "both_controls")], [2, 1, 1])
            self.assertEqual(r["changes"], dict(encoder=dict(higher=1), capture=dict(lower=1), server=dict(equal=1)))

    def test_missing_encoder_read_does_not_remove_worker_information(self):
        take = sample()
        phase = take["one_packet"][0]["encoder_phase"]
        phase["after"]["encoder"] = None
        change = review(take)["rows"][0]["change"]
        self.assertEqual(change, dict(encoder="unknown", capture="lower", server="equal"))
        phase["before"] = None
        r = review(take)
        self.assertEqual(r["both_controls"], 0)
        self.assertEqual(set(r["rows"][0]["change"].values()), {"unknown"})

    def test_outside_does_not_imply_later_without_ordered_worker_samples(self):
        from fixture_load import wait_charges
        take = sample()
        entry = take["one_packet"][0]
        workers = take["paired_workers"]
        for wait, limits, expected in [(2777831, [0, 24232], 2753599), (532803, [351902]*2, 180901),
                                       (22, [10, 30], 0), (30, [None, None], None)]:
            entry["whole"]["capture"]["wait_ns"] = limits
            charges = wait_charges(entry, workers, [wait, None])
            self.assertEqual(charges["system"], dict(outside_min_ns=expected, after_min_ns=None))
            self.assertEqual(charges["microphone"], dict(outside_min_ns=None, after_min_ns=None))
        with self.assertRaises(ValueError):
            wait_charges(entry, workers, [-1, 10])

    def test_bound_later_charge_with_verified_order_without_summing_routes(self):
        from fixture_load import wait_charges
        take = sample()
        entry = take["one_packet"][0]
        workers = take["paired_workers"]
        workers["packets"]["microphone"][0] = dict(
            samples_ns=[[-2000000, -1900000], [400000, 500000]],
            read=dict(capture=[100, 150]), through_driver_max_ns=5)
        entry["whole"]["capture"]["wait_ns"] = [0, 20]
        charges = wait_charges(entry, workers, [120, 120])
        self.assertEqual(charges["microphone"], dict(outside_min_ns=100, after_min_ns=115))
        self.assertEqual(charges["system"], dict(outside_min_ns=100, after_min_ns=None))
        with self.assertRaisesRegex(ValueError, "outside read"):
            wait_charges(entry, workers, [120, 180])

    def test_distinguish_unordered_counter_reads_from_zero_lower_bounds(self):
        from fixture_load import charge_counts, wait_charges
        take = sample()
        entry = take["one_packet"][0]
        workers = take["paired_workers"]
        self.assertEqual(review(take)["charge_counts"]["after_min_ns"]["system"]["unknown"], 1)
        rows = []
        for wait, upper in [(2911715, 0), (2709655, 8342), (2656516, 2656516)]:
            for name in ("system", "microphone"):
                workers["packets"][name][0] = dict(samples_ns=[[-2000000, -1900000], [400000, 500000]],
                                                    read=dict(capture=[wait, wait]))
            entry["whole"]["capture"]["wait_ns"] = [0, upper]
            rows.append(dict(charges=wait_charges(entry, workers, [wait, wait])))
        workers["packets"]["system"][0]["read"]["capture"] = [3000000, 3000000]
        workers["packets"]["microphone"][0] = None
        rows.append(dict(charges=wait_charges(entry, workers, [3000000, 3000000])))
        summary = charge_counts(rows)
        later = summary["after_min_ns"]
        self.assertEqual(later["system"], dict(unknown=0, zero_bound=1, positive=3))
        self.assertEqual(later["microphone"], dict(unknown=1, zero_bound=1, positive=2))
        self.assertEqual(later["both_positive"], 2)
        self.assertEqual(summary["outside_min_ns"]["both_positive"], 3)
        self.assertEqual(charge_counts([])["after_min_ns"]["both_positive"], 0)

    def test_unrelated_clock_or_changed_evidence_is_rejected(self):
        self.assertFalse(distance(80_021_000, 30))
        for field, bad in (("span_ns", 533333), ("offset_ns", 10**9), ("offset_ns", -1)):
            t = sample()
            t["one_packet"][0]["encoder_phase"]["after"][field] = bad
            with self.assertRaisesRegex(ValueError, "spacing"):
                review(t)
        for field, value in (("shift", 30), ("shift", 25.0)):
            t = sample()
            t["one_packet"][0]["encoder_phase"][field] = value
            with self.assertRaisesRegex(ValueError, "paired gap"):
                review(t)
        t = sample()
        t["one_packet"][0]["following"]["microphone"] = 0
        with self.assertRaisesRegex(ValueError, "counter windows"):
            review(t)

    def test_duplicate_or_reassigned_packet_and_failed_profile(self):
        t = sample()
        t["one_packet"].append(t["one_packet"][0])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            review(t)
        t = sample()
        t["one_packet"][0]["indices"]["system"] = 1
        with self.assertRaisesRegex(ValueError, "moved"):
            review(t)
        with self.assertRaisesRegex(ValueError, "complete locked"):
            review(sample() | dict(discontinuity={}))
