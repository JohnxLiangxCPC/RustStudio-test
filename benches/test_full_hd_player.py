"""Guard timing and partial overlaps across playback changes."""
from unittest import TestCase
from unittest.mock import patch

from full_hd_player import INPUTS, schedule_report, transition_audio


class TemporaryPlayback(TestCase):
    def test_worker_samples_conserve_all_counters_across_transition_edges(self):
        points = [(t, t+1, (t, t*2, t*3)) for t in (10, 20, 30, 70, 80, 100)]
        rows = schedule_report(points)
        self.assertEqual([r["phase"] for r in rows], ["before", "join", "during", "leave", "after"])
        self.assertEqual([r["wait_ns"] for r in rows], [20, 20, 80, 20, 40])
        self.assertEqual(sum(r["slices"] for r in rows), 270)
        early = schedule_report(points, player_first=True)
        self.assertEqual([r["phase"] for r in early], ["before", "leave", "during", "join", "after"])
        self.assertEqual([r["wait_ns"] for r in early], [20, 20, 80, 20, 40])
        for bad in (points[:-1], list(reversed(points))):
            with self.assertRaises(ValueError):
                schedule_report(bad)

    def test_each_input_has_its_own_packet_position(self):
        report = {key: dict(boundaries=[dict(startup=True), dict(start=5000+i*10)])
                  for i, key in enumerate(INPUTS)}
        tracks = dict(system=dict(losses=[dict(start=195, frames=20)]),
                      microphone=dict(losses=[dict(start=9800, frames=40)]))
        with patch("full_hd_player.stereo_windows", side_effect=lambda p, offsets: list(offsets)):
            transition_audio(report, None, tracks, 10000)
            a, b = [report[k]["boundaries"][1] for k in INPUTS]
            self.assertEqual(a["missing"], dict(system=15, microphone=0))
            self.assertEqual(b["missing"], dict(system=5, microphone=10))
            self.assertEqual((a["tones"][0], b["tones"][-1]), (200, 9330))
            self.assertNotIn("tones", report["system"]["boundaries"][0])
            with self.assertRaises(ValueError):
                transition_audio(report, None, tracks, 9809)
