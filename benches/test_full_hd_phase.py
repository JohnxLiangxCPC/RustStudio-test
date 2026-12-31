from math import sin, tau
from unittest import TestCase
from unittest.mock import patch

from full_hd_phase import BINS, LEAD_IN, RATE, WINDOW, compare, measure


class PhaseComparison(TestCase):
    def setUp(self):
        self.origin = 3 * WINDOW
        self.frames = 2 * self.origin
        self.pcm = [float("nan")] * (2 * LEAD_IN)
        for i in range(self.frames):
            delay = 384 if i >= self.origin else 0
            for sign in (1, -1):
                self.pcm.append(0.05 * sin(tau * 660 * (i - 2 * sign * delay) / RATE)
                                + 0.25 * sin(tau * 440 * (i - sign * delay) / RATE))

    def read(self, source="system", losses=()):
        return measure(self.pcm, self.origin, self.frames, source, losses)

    def test_stereo_signed_wrapping_and_bin_separation(self):
        for source, expected in (("system", 0.44), ("microphone", 0.48)):
            left, right = self.read(source)["channels"]
            self.assertEqual(left["cycles"], [0, expected, 0])
            self.assertEqual(right["cycles"], [0, -expected, 0])

    def test_weak_channel_and_overlaps_remove_only_affected_pairs(self):
        self.pcm[1::2] = [0.0] * (len(self.pcm) // 2)
        rows = [dict(start=WINDOW-1, frames=1), dict(start=2*WINDOW, frames=2*WINDOW)]
        result = self.read(losses=rows)
        self.assertEqual(result["overlaps"], [True, False, False, False])
        left, right = result["channels"]
        self.assertEqual(left["cycles"], [None, 0.44, 0])
        self.assertEqual(right["cycles"], [None] * 3)

    def test_incomplete_and_nonfinite_references_fail(self):
        self.pcm[-1] = float("nan")
        for _ in range(3):
            with self.assertRaises(ValueError):
                self.read()
            self.pcm.pop()

    def test_control_uses_nominal_centers_and_switch_uses_each_packet(self):
        tracks = {k: dict(losses=[]) for k in BINS}
        for size in (512, 256, 128):
            report = dict(switch=[512, size, 512])
            for i, k in enumerate(BINS):
                extra = [] if size == 512 else [dict(start=100+i), dict(start=300+i)]
                report[k] = dict(boundaries=[dict(startup=True)] + extra)
            with patch("full_hd_phase.measure", side_effect=lambda p, s, f, k, l: s):
                compare(report, None, tracks, 0)
                for i, k in enumerate(BINS):
                    expected = [15*RATE, 45*RATE] if size == 512 else [100+i, 300+i]
                    self.assertEqual(report[k]["phase"], expected)
                report["system"]["boundaries"].append(dict(start=500))
                with self.assertRaises(ValueError):
                    compare(report, None, tracks, 0)
