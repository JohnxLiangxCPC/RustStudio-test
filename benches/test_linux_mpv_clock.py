import unittest

from linux_mpv_clock import report


class PlayerClock(unittest.TestCase):
    def test_separate_paired_position_and_player_sync(self):
        rows = [{"time-pos": 0},
                {"time-pos": 0, "audio-pts": 0.02, "avsync": -0.01},
                {"time-pos": 0.75, "audio-pts": 0.75, "avsync": 0.005},
                {"audio-pts": 0.9}]
        self.assertEqual(report(rows), dict(polls=4, paired=2, first=[0.02, 0, -0.01],
                                            last=[0.75, 0.75, 0.005],
                                            peak_avsync=0.01, peak_position_delta=0.02))

    def test_reject_stale_and_missing_clocks(self):
        for rows in [[], [{"audio-pts": 1, "time-pos": 1}],
                     [{"audio-pts": 1, "time-pos": 1, "avsync": 0}]*20,
                     [{"audio-pts": 1, "time-pos": 1, "avsync": float("nan")}]]:
            with self.assertRaises(ValueError):
                report(rows)
