import unittest
from unittest.mock import patch

import compact_xruns as compact
import full_hd_capture as hd


class CompactXruns(unittest.TestCase):
    def setUp(self):
        self.cycles = [dict(sequence=i, stamp=i*3000000, duration=144, inputs=dict(node=c))
                       for i, c in enumerate([0, 1, 2, 4])]
        self.edges = [dict(packet_index=10+i, before=i*144, after=(i+1)*144, wait_class=k)
                      for i, k in enumerate("LS")]
        self.ranges = [dict(system=dict(gaps=g), frames=i)
                       for i, g in enumerate([[0], [1], [0, 1], []], 1)]

    def read(self):
        return compact.compare("system", "node", self.cycles, self.edges, 30, self.ranges)

    def test_shared_increments_and_ambiguous_losses_never_double_count(self):
        result = self.read()
        self.assertEqual(result["increments"], dict(interval_only=1, shared=1, following_only=2, remainder=0))
        self.assertEqual(result["windows"]["reached"]["both"], dict(gaps=1, missing=1))
        self.assertEqual(result["windows"]["below"]["both"], dict(gaps=1, missing=2))

    def test_do_not_interpolate_missing_or_ambiguous_cycles(self):
        self.cycles[3]["sequence"] += 1
        result = self.read()
        self.assertEqual(result["scopes"], dict(matched=1, skipped=1))
        self.assertEqual(result["windows"]["below"]["unknown"]["missing"], 2)
        self.cycles.insert(2, dict(self.cycles[1]))
        for i, cycle in enumerate(self.cycles):
            cycle["sequence"] = i
        self.assertEqual(self.read()["scopes"], dict(ambiguous=2))
        self.cycles[1]["sequence"] = 0
        with self.assertRaises(ValueError):
            self.read()

    def test_pair_uses_delivery_identity_and_separate_rejection_cycle(self):
        def joined(events):
            return compact.compare("system", "node", self.cycles, self.edges, 30,
                                   self.ranges, events)["repeat_windows"]

        self.assertEqual(joined({}), [])
        self.assertIsNone(joined(None))
        event = dict(gap=1, cycle=288, intact=True, prior=2, repeated=0, dispatch=None, channels={}, alignment={})
        self.assertEqual(joined({12: event}), [dict(gap=1, wait="below", scope="matched", during=1,
                                                  following=2, intact=True, rejection_tick="same", dispatch=None, channels={},
                                                  alignment={}, prior_missing=2, repeated_missing=0)])
        for cycle, expected in [(432, "next"), (144, "earlier"), (700, "unknown")]:
            self.assertEqual(joined({12: dict(event, cycle=cycle)})[0]["rejection_tick"], expected)
        for packet in (11, 13):
            with self.assertRaises(ValueError):
                joined({packet: event})
        self.cycles[3]["sequence"] += 1
        pair, = joined({12: event})
        self.assertEqual((pair["scope"], pair["rejection_tick"]), ("skipped", "unknown"))
        self.assertIsNone(pair["during"])
        self.assertIsNone(pair["following"])

    def test_duplicate_clock_does_not_pick_a_rejection_cycle(self):
        self.assertEqual(compact.rejection_tick((0, 1), [2, 3]), "ambiguous")
        self.assertEqual(compact.rejection_tick("ambiguous", [2]), "unknown")
        self.assertEqual(compact.rejection_tick((0, 1), [3]), "later")

    def test_profiler_failure_retains_audio_and_decoding_checks(self):
        for bad in (dict(compact_gap_tail=True), dict(no_profiler=True), dict(player_frames=None),
                    dict(server_pause_ms=10), dict(packet_clocks_only=True)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                hd.trial(None, None, None, None, {}, compact_xruns=True, **(dict(player_frames=128) | bad))
        report = dict(input_sizes={}, capture={})
        with (patch("compact_gaps.summarize", return_value=({"system": {}}, {"cycle": 123}, [])),
              patch.object(compact, "analyze", side_effect=ValueError("bad profile")),
              patch.object(hd, "verify_files", return_value=[1]), patch.object(hd, "capture_schedule"),
              self.assertRaisesRegex(ValueError, "bad profile")):
            hd.finish_ordinary(report, None, (0, 1), packet_text="", compact=True, profile=(None, {}))
        self.assertTrue(report["profiler"])
        self.assertEqual(report["stage"], "compact profiler")
        self.assertEqual(report["compact_gaps"], {"system": {}})
        self.assertNotIn("cycle", str(report))
        self.assertEqual(report["files"], [1])
        self.assertIn("capture_schedule", report)
