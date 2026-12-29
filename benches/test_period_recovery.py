"""Negative controls for the variable-period replay report and decoded PCM."""
from copy import deepcopy
import importlib.util
from pathlib import Path
import tempfile
import unittest

from period_recovery import LEAD_IN, RATE, markers, verify_coverage


class CoverageTests(unittest.TestCase):
    def setUp(self):
        self.row = dict(seconds=60, inject=True, shared=86)
        for index, (name, rate) in enumerate([("system", 48006), ("microphone", 47991)]):
            events = []
            for group in range(6):
                if group % 3 in (0, index+1):
                    skip = 53 if group % 2 else 73
                    start = group * RATE * 10 + 114000 + 20 * index
                    events.append([group, skip, start, start + skip])
            self.row[name] = dict(hz=rate, events=events, holes=252, ppm=(rate-RATE)*1e6/RATE,
                                  windows=55, measured=55*RATE, interrupted=4*RATE, pending=RATE,
                                  device_frames=60*RATE+252)

    def test_only_physical_intersection_counts_once(self):
        result = verify_coverage(self.row)
        self.assertEqual((result["shared"], result["either"], result["shared_events"]), (86, 418, 2))
        # Same durations, no overlapping positions.
        for event in self.row["system"]["events"]:
            event[2] += 300
            event[3] += 300
        with self.assertRaisesRegex(ValueError, "shared"):
            verify_coverage(self.row)

    def test_reject_clock_and_schedule_corruption(self):
        for key, value in (("ppm", float("nan")), ("ppm", 0), ("pending", -1),
                           ("holes", 253), ("events", []), ("device_frames", RATE), ("windows", 0)):
            row = deepcopy(self.row)
            row["microphone"][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                verify_coverage(row)


@unittest.skipUnless(importlib.util.find_spec("numpy"), "PCM marker checks require NumPy")
class MarkerTests(unittest.TestCase):
    def test_packet_padding_and_independent_marker_channels(self):
        import numpy as np
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pcm"
            total = RATE+LEAD_IN
            block = np.zeros((total + (-total) % 1024, 2), dtype="<f4")
            for channel, frame in enumerate((24000, 28800)):
                first = LEAD_IN + frame
                block[first:first+480, channel] = 0.75
            block.tofile(path)
            self.assertEqual(markers(path, 1, LEAD_IN).tolist(), [[0, 0]])
            for bad in (block[:-1], block[::-1], block[:, ::-1]):
                bad.tofile(path)
                with self.assertRaises(ValueError):
                    markers(path, 1, LEAD_IN)
