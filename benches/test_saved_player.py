"""Validate naturally clean saves without requiring a forced pause."""
import unittest

from saved_player import review


def fixture():
    lines = []
    for locked in (0, 1):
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
    def evaluate(self, text):
        def inspect(path, fps, count):
            self.assertEqual((fps, count), (30, 33))
            return dict(pictures=count, path=path)

        return review(text, ["first", "second"], inspect, 256, 2)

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

    def test_gap_does_not_count_as_clean(self):
        with self.assertRaises(ValueError):
            self.evaluate(fixture().replace("Lite clean pair", ""))
