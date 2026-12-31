"""Test comparisons on exactly contiguous packet timestamps."""
import unittest

from steady_wait import check_totals, compare_waits, parse

LOG = """system contiguous timing: 2 retained, 1 unmatched, 1 unavailable, 0 omitted
system contiguous waits: cycle 48960 step 480 ns 500000 0"""


class ContiguousWait(unittest.TestCase):
    def setUp(self):
        self.cycles = [dict(stamp=10**9+i*10**7, duration=480) for i in range(6)]
        self.samples = [(dict(signal_state="current", signal_ns=offset, wake_ns=None), "flat")
                        for offset in (0, 9_600_000, 100_000, 200_000, 300_000, 400_000)]

    def compare(self, log=LOG, spans=()):
        return compare_waits(log, "system", self.cycles, self.samples, spans)

    def test_compressed_notifications_with_zero_and_equal_wait(self):
        out = self.compare()
        self.assertEqual((out["eligible"], out["nominal"]), (2, 0))
        self.assertEqual(out["current"], dict(reached=1, below_nominal_reached=1, under_half=1,
                                             minimum_ns=500000, example=dict(input_ns=500000,
                                                                             wait_ns=500000, frames=480)))
        self.assertEqual(out["following"]["reached"], 0)
        self.samples[2][0]["signal_ns"] = 9_700_000
        out = self.compare()
        self.assertEqual(out["following"]["below_nominal_reached"], 1)
        self.assertEqual(out["current"]["reached"], 0)
        out = self.compare(LOG.replace("500000", "10000000"))
        self.assertEqual((out["nominal"], out["following"]["below_nominal_reached"]), (1, 0))

    def test_excludes_missing_ambiguous_or_overlapping_observations(self):
        self.assertEqual(self.compare(spans=[(0, 1)])["excluded"]["gap"], 1)
        self.assertEqual(self.compare(spans=[None])["excluded"]["gap"], 2)
        self.samples[2][0].update(signal_state="previous", signal_ns=-1)
        self.assertEqual(self.compare()["excluded"]["signal"], 2)
        self.samples[4] = (self.samples[4][0], "rise")
        self.assertEqual(self.compare()["excluded"]["counter"], 2)
        self.cycles[1]["duration"] = 240
        self.assertEqual(self.compare()["excluded"]["clock"], 1)
        self.assertNotIn("eligible", compare_waits(LOG, "system", [], [], []))

    def test_duplicate_second_packet_does_not_add_evidence(self):
        duplicate = LOG[:-2] + "\nsystem contiguous waits: cycle 48960 step 480 ns 0"
        self.assertEqual(self.compare(duplicate)["excluded"]["duplicate"], 2)

    def test_rejects_incomplete_or_out_of_range_records(self):
        for bad in (LOG[:-2], LOG.replace("step 480", "step 0"), LOG.replace("0 omitted", "1 omitted"),
                    LOG.replace("500000", str(2**64)), LOG.replace("48960", str(2**64-1)),
                    LOG.replace("2 retained", "130 retained") + " 0"*128, LOG + "\n" + LOG):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse(bad, "system")

    def test_reconciles_all_pairs_and_scheduler_buckets(self):
        counts = dict(below=2, reached=1, unavailable=1)
        check_totals(self.compare(), dict(pairs=4, runnable=counts))
        for group in (dict(pairs=5, runnable=counts), dict(pairs=4, runnable=dict(counts, below=1, reached=2)),
                      dict(pairs=4, runnable=dict(counts, reached=2, unavailable=0))):
            with self.assertRaises(ValueError):
                check_totals(self.compare(), group)
