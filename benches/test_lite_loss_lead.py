import unittest

from lite_loss_lead import summarize


def window(n, loss=(0, 0, 0), rises=(0, 0), wait=10, elapsed=100):
    return dict(start=20*n, frames=19, missing=loss, edges=int(rises is not None),
                xruns=rises, elapsed_ns=elapsed, wait_ns=wait)


def capture(*windows):
    return dict(nice=0, connected_mix=dict(windows=windows, skipped=0))


class LeadTests(unittest.TestCase):
    def test_only_previous_clean_window_contributes_time_and_increments(self):
        row = capture(window(0, rises=(2, 0), wait=120), window(1, (2, 0, 0), (8, 3), wait=55),
                      window(2, (3, 1, 1), wait=90), window(3))
        sources = {r["source"]: r for r in summarize([row])}
        system, mic = sources["system"], sources["microphone"]
        self.assertEqual((system["lead"], system["lead_wait_ns"], system["lead_elapsed_ns"]), (1, 120, 100))
        self.assertEqual((system["lead_rising"], system["lead_xruns"]), (1, 2))
        self.assertEqual((system["missing"], system["last_clean"]), (2, 1))
        self.assertEqual((mic["clear"], mic["lead_wait_ns"], mic["lead_xruns"]), (1, 55, 3))
        self.assertNotIn("clear_rising", mic)

    def test_rising_after_loss_is_split_by_next_outcome(self):
        missing = (4, 1, 1)
        row = capture(window(0, missing), window(1, rises=(1, 2)), window(2, missing),
                      window(3, rises=(1, 0)), window(4))
        sources = {r["source"]: r for r in summarize([row])}
        system, mic = sources["system"], sources["microphone"]
        self.assertEqual((system["lead_rising_after_loss"], system["clear_rising_after_loss"]), (1, 1))
        self.assertEqual(mic["lead_rising_after_loss"], 1)
        self.assertNotIn("clear_rising_after_loss", mic)

    def test_no_cross_take_neighbors_or_false_zero_measurements(self):
        first = capture(window(0, rises=None), window(1, rises=(5, 5)))
        second = capture(window(0, (5, 5, 5)))
        pair = dict(low_priority=1, mode="shared", attempts=[first, second])
        rows = summarize([pair])
        self.assertEqual(len(rows), 4)
        for r in rows:
            self.assertNotIn("lead", r)
            if r["nice"] == 19:
                self.assertEqual((r["clear_unobserved"], r["last_clean"]), (1, 1))
            else:
                self.assertEqual(r["missing"], 1)

    def test_unequal_intervals_retain_raw_sums(self):
        row = capture(window(0, wait=5, elapsed=12), window(1, wait=30, elapsed=80), window(2))
        for r in summarize([row]):
            self.assertEqual((r["clear_wait_ns"], r["clear_elapsed_ns"]), (35, 92))

    def test_refuse_to_bridge_skipped_or_inconsistent_observations(self):
        row = capture(window(0), window(1))
        row["connected_mix"]["skipped"] = 1
        with self.assertRaisesRegex(ValueError, "every"):
            summarize([row])
        for change in (dict(start=18), dict(edges=0), dict(xruns=None), dict(wait_ns=-1),
                       dict(elapsed_ns=0), dict(xruns=(1, -1)), dict(missing=(15, 5, 0))):
            with self.subTest(change=change), self.assertRaises(ValueError):
                summarize([capture(window(0), dict(window(1), **change))])
