"""Protect phase boundaries and unknown xrun counters in Lite playback tests."""
from unittest import TestCase

from lite_player_route import INPUTS, NODES, correlate


class PlayerRoute(TestCase):
    def setUp(self):
        self.changes = [1_500_000, 3_500_000, 5_500_000, 7_500_000]
        self.cycles = [dict(stamp=i*1_000_000, sequence=5+i, driver_xruns=int(i >= 7),
                            inputs={NODES[0]: int(i >= 5), NODES[1]: 0, "pw-play": i})
                       for i in range(10)]
        self.pairs = {k: [(48*i, 48*(i+1)) for i in range(9)] for k in INPUTS}

    def read(self):
        return correlate(self.cycles, self.changes, self.pairs)

    def test_only_enclosed_intervals_get_one_phase(self):
        row = self.read()
        gaps = row["gaps"]["system"]
        self.assertEqual([g["phase"] for g in gaps],
                         ["before", "crossing", "joining", "crossing", "playing", "crossing",
                          "closing", "crossing", "after"])
        self.assertEqual([g["xruns"]["system"] for g in gaps], [0]*4+[1]+[0]*4)
        self.assertEqual(gaps[6]["xruns"]["driver"], 1)
        self.assertEqual(row["xruns"]["playback"], 9)
        self.assertIsNone(row["xruns"]["source"])

    def test_missing_counters_and_unmatched_clocks(self):
        del self.cycles[1]["driver_xruns"]
        self.pairs["system"] = [(0, 96), (0, 95), (48, 48), (96, 48), (96, 144)]
        rows = self.read()["gaps"]["system"]
        self.assertIsNone(rows[0]["xruns"]["driver"])
        self.assertEqual(rows[0]["xruns"]["playback"], 2)
        self.assertEqual(rows[1:4], [None]*3)
        self.assertEqual(rows[4]["xruns"]["driver"], 0)

    def test_reset_duplicate_tick_and_missing_cycles(self):
        for key, value in (("sequence", 12), ("stamp", 2_000_001), ("driver_xruns", 8)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                correlate([*self.cycles[:3], dict(self.cycles[3], **{key: value}), *self.cycles[4:]],
                          self.changes, self.pairs)
        self.changes.reverse()
        with self.assertRaisesRegex(ValueError, "outside"):
            self.read()
