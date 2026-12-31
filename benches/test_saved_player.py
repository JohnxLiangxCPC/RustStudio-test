"""Validate naturally clean saves without requiring a forced pause."""
import unittest

from saved_player import order_cases, review


def fixture(order=(0, 1)):
    lines = []
    for locked in order:
        lines.extend(["Lite period request " + str(locked), "Lite saved 33 frames",
                      "Lite saved holes 0 0 0", "Lite opened worker CPUs 2", "Lite saved worker CPUs 2",
                      "Lite saved scheduling 2000000000 10000 1000",
                      "Lite recording scheduling 1100000000 5000 500",
                      "Lite rates Saved buffer gaps  ·  720p30  ·  1.100 s  ·  ms/min"
                      "  ·  System 0.00  ·  Mic 0.00  ·  Both 0.00  ·  Either input (overlap counted once) 0.00",
                      *(["Lite saved packets 256 256", "Lite raw totals 210 53760 0"] * 2),
                      "Lite length report end"])
    return "\n".join(lines + ["Lite clean pair", ""])


class SavedPlayer(unittest.TestCase):
    def test_opposite_order_with_fresh_players_on_each_cpu(self):
        cases = order_cases()
        self.assertEqual(len(cases), 16)
        self.assertEqual([i for i, _ in cases[::2]], [2, 3, 4, 5, 8, 9, 10, 11])
        for (i, a), (j, b) in zip(cases[::2], cases[1::2], strict=True):
            self.assertEqual(i, j)
            self.assertIs(a, not b)
        for (i, a), (j, b) in zip(cases[:8:2], cases[14:6:-2], strict=True):
            self.assertEqual(i+j, 13)
            self.assertIs(a, not b)

    def test_reverse_order_without_holes(self):
        pair = self.evaluate(fixture((1, 0)), True)
        self.assertEqual([t["steady_requested"] for t in pair], [True, False])
        with self.assertRaises(ValueError):
            self.evaluate(fixture(), True)

    def evaluate(self, text, hold_first=False):
        def inspect(path, fps, count):
            self.assertEqual((fps, count), (30, 33))
            return dict(pictures=count, path=path)

        return review(text, ["first", "second"], inspect, 256, 2, hold_first=hold_first)

    def test_both_clean(self):
        pair = self.evaluate(fixture())
        self.assertEqual([t["decoded"]["path"] for t in pair], ["first", "second"])
        self.assertEqual([t["steady_requested"] for t in pair], [False, True])
        self.assertEqual(pair[1]["recording_worker"]["wait_ns"], 500)

    def test_reject_inconsistent_observations(self):
        for old, new in (("holes 0", "holes 1"), ("period request 1", "period request 0"),
                         ("53760", "53759"), ("packets 256", "packets 128"),
                         ("1.100 s", "1.200 s"), ("worker CPUs 2", "worker CPUs 1"),
                         ("recording scheduling 1100000000 5000 500", "recording scheduling unavailable"),
                         ("Lite clean pair", "Lite comparison hidden\nLite clean pair"),
                         ("Lite saved 33 frames", "Lite missing")):
            with self.subTest(old=old), self.assertRaises(ValueError):
                self.evaluate(fixture().replace(old, new, 1))

    def test_clean_full_hd_requires_matching_report(self):
        def inspect(path, fps, count):
            return dict(pictures=count)
        text = fixture().replace("720p30", "1080p30")
        pair = review(text, ["one", "two"], inspect, 256, 2, mode="1080p30")
        self.assertTrue(all("1080p30" in t["rates"] for t in pair))
        with self.assertRaises(ValueError):
            review(text, ["one", "two"], inspect, 256, 2)

    def test_gap_does_not_count_as_clean(self):
        with self.assertRaises(ValueError):
            self.evaluate(fixture().replace("Lite clean pair", ""))
