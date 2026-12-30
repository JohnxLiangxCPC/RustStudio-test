"""AAC coverage checks for precisely located Full HD mixer losses."""
from array import array
import math
import unittest

from full_hd_audio import LEAD_IN, SHORT, measure


def loss(start, frames):
    return dict(start=start, frames=frames, system=dict(gaps=[0]), microphone=dict(gaps=[1]))


class DecodedLosses(unittest.TestCase):
    def setUp(self):
        self.pcm = array("f", [0.0]) * (5*2048)

    def test_shift_only_verified_pause_and_keep_worker_interval(self):
        from full_hd_capture import checkpoints
        self.assertEqual(checkpoints(False, 0), (1, 58))
        self.assertEqual(checkpoints(True, 0), (1, 30, 58))
        self.assertEqual(checkpoints(True, 35), (1, 29.965, 58))
        self.assertEqual(checkpoints(True, 55), (1, 29.945, 58))
        for enabled, advance in [(False, 1), (True, -1), (True, 56), (True, True), (True, 1.5)]:
            with self.assertRaises(ValueError):
                checkpoints(enabled, advance)

    def test_recovery_can_straddle_end_of_restart_packet(self):
        # At frame 2256, 240 frames remain in the restarted decoder's first packet.
        row, = measure(self.pcm, self.pcm, [3, 2], 3400, [loss(2000, 256)])
        self.assertEqual(row["missing"]["restart_frames"], 256)
        self.assertEqual(row["after"]["restart_frames"], 240)

    def test_cut_inside_shared_loss_uses_one_lead_and_two_channels(self):
        # Three packets put the restart at mix frame 1472.
        for i in range(1344, 1600):
            pos = 2*(LEAD_IN+i)
            self.pcm[pos] = 0.25
            self.pcm[pos+1] = -0.5
        separate = self.pcm[:]
        for i in range(1472, 1600):
            separate[2*(LEAD_IN+i)] = 0
        row, = measure(separate, self.pcm, [3, 2], 3400, [loss(1344, 256)])
        self.assertEqual(row["inputs"], dict(system=[0], microphone=[1]))
        w = row["missing"]
        self.assertEqual(w["restart_frames"], 128)
        self.assertEqual(w["continuous"]["rms"], [0.25, 0.5])
        self.assertAlmostEqual(w["independent"]["rms"][0], math.sqrt(0.25**2/2))
        self.assertEqual(w["max_difference"], 0.25)
        self.assertEqual(row["before"]["restart_frames"], 0)
        self.assertEqual(row["after"]["restart_frames"], SHORT)

    def test_never_use_priming_padding_or_another_loss_as_reference(self):
        rows = [loss(0, 128), loss(128+SHORT-1, 128), loss(3400-128, 128)]
        a, b, c = measure(self.pcm, self.pcm, [3, 2], 3400, rows)
        self.assertIsNone(a["before"])
        self.assertIsNone(a["after"])
        self.assertIsNone(b["before"])
        self.assertIsNone(c["after"])
        self.assertEqual(c["before"]["independent"]["rms"], [0, 0])

    def test_both_tones_after_gap_on_both_speakers(self):
        for i in range(SHORT):
            value = sum(.12*math.sin(2*math.pi*hz*i/48000) for hz in (440, 660))
            j = 2*(LEAD_IN+128+i)
            self.pcm[j] = self.pcm[j+1] = value
        a, b = measure(self.pcm, self.pcm, [5], 3400, [loss(0, 128), loss(128+SHORT, 1)])
        self.assertEqual(a["after"], b["before"])
        for side in ("left", "right"):
            self.assertEqual(a["after"]["continuous"]["tones"][side], dict(system="1", microphone="1"))

    def test_reject_invalid_lengths_overlaps_and_nonfinite_samples(self):
        for counts, ranges in [([4], []), ([5], [loss(3399, 2)]), ([5], [loss(0, 2), loss(1, 4)])]:
            with self.assertRaises(ValueError):
                measure(self.pcm, self.pcm, counts, 3400, ranges)
        with self.assertRaises(ValueError):
            measure(self.pcm[:-1], self.pcm, [5], 3400, [])
        self.pcm[2*LEAD_IN] = float("nan")
        with self.assertRaisesRegex(ValueError, "nonfinite"):
            measure(self.pcm, self.pcm, [5], 3400, [loss(0, 1)])
