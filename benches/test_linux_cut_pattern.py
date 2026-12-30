import unittest

from linux_cut_stop import weak_bins
from linux_cut_pattern import reconcile_markers, stripes, timing


REPORT = """PipeWire 720p30: 33 output frames, 2 repeated, 1 capture queue drops, max video vs latest audio timestamp distance 0.100 ms
Expired video frames discarded: 2
PipeWire source: 1280x720 VideoFormat::RGB, 32 conversions in 1010.100 ms
PipeWire receipt gap: peak 67.045 ms at frame 15 (source PTS step 66.667 ms, prior conversion 1.229 ms)
Playout wake: 33 slots, mean 1.025 ms late, 0 over 1/30 s, peak 2.003 ms at slot 20 (before poll 0.000 ms late, audio poll 2.004 ms, video drain 0.001 ms, prior submit 0.808 ms)
"""


def source(track):
    return f"slots={len(track)} frames={track.count('T')} busy={track.count('B')}\nmarkers={track}\n"


def picture(*rows):
    raw = bytearray([200] * 720)
    for row in rows:
        raw[row * 8:row * 8 + 8] = b'\xff' * 8
    return raw


class Markers(unittest.TestCase):
    def test_timing(self):
        self.assertEqual(timing(REPORT, 33), dict(
            source_size="1280x720", conversions=32, dropped=1, expired=2,
            peak_receipt_us=67045, receipt_step_us=66667, late_over_period=0,
            peak_wake_us=2003, wake_slot=20, queue_retries=0))
        queue = "Encoder queue recovered on 1 intervals, longest retry 0.331 ms\n"
        self.assertEqual(timing(REPORT + queue, 33)["queue_retries"], 1)

    def test_bad_timing(self):
        for report in (REPORT * 2, REPORT.replace("33 slots", "32 slots"),
                       REPORT.replace("slot 20", "slot 33"), REPORT.replace("VideoFormat::", "")):
            with self.assertRaises(ValueError):
                timing(report, 33)

    def test_lead_only_once(self):
        ids = stripes(bytes(720) + picture(0) + picture(28), 3, True)
        ids.extend(stripes(picture(28) + picture(30), 2, False))
        self.assertEqual(ids, [0, 28, 28, 30])

    def test_one_complete_stripe_required(self):
        partial = picture(22)
        partial[22 * 8] = 220
        for frame in (picture(), partial, picture(1, 2), picture(5)[:-1]):
            with self.assertRaises(ValueError):
                stripes(frame, 1, False)
        with self.assertRaises(ValueError):
            stripes(picture() + picture(0), 2, True)

    def test_controlled_omissions_at_midpoint_and_rotation(self):
        track = "".join("X" if i in (14, 29) else "T" for i in range(34))
        ids = [i - 1 if track[i] == "X" else i for i in range(33)]
        stats = dict(submitted=33, repeats=2, longest=dict(start=14, frames=1))
        row = reconcile_markers(source(track), "pair", ids, stats, 32)
        self.assertEqual(row["repeat_slots"], [14, 29])
        self.assertEqual(row["bypassed"], [])
        for bad in (dict(stats, repeats=1), dict(stats, longest=dict(start=29, frames=1))):
            with self.assertRaises(ValueError):
                reconcile_markers(source(track), "pair", ids, bad, 32)
        with self.assertRaises(ValueError):
            reconcile_markers(source(track), None, ids, stats, 32)

    def test_busy_and_timer_holes_are_not_submissions(self):
        stats = dict(submitted=5, repeats=2, longest=dict(start=1, frames=2))
        row = reconcile_markers(source("TB.TTT"), None, [0, 0, 0, 3, 5], stats, 3)
        self.assertEqual(row["bypassed"], [4])
        self.assertEqual(row["repeat_slots"], [1, 2])

    def test_unsent_reversed_or_out_of_bounds(self):
        for ids in ([0, 1], [0, 2], [3, 0], [0, 4]):
            with self.assertRaises(ValueError):
                reconcile_markers(source("TB.T"), None, ids, dict(submitted=2, repeats=0), 2)

    def test_producer_and_conversion_counts(self):
        stats = dict(submitted=2, repeats=0)
        for log, count in ((source("TT"), 1), (source("TT"), 3), (source("T" * 91), 2),
                           (source("TT").replace("busy=0", "busy=1"), 2), (source("TT") * 2, 2)):
            with self.assertRaises(ValueError):
                reconcile_markers(log, None, [0, 1], stats, count)

    def test_repeat_crossing_rotation(self):
        log = source("T" * 29 + "XXXTT")
        for initial in (0, 1, 2, 3):
            ids = list(range(initial, 29)) + [28] * 3 + [32, 33]
            stats = dict(submitted=len(ids), repeats=3, longest=dict(start=29 - initial, frames=3))
            if initial < 3:
                row = reconcile_markers(log, "boundary", ids, stats, 31)
                self.assertIn(29, row["repeat_slots"])
            else:
                with self.assertRaisesRegex(ValueError, "second file"):
                    reconcile_markers(log, "boundary", ids, stats, 31)

    def test_weak_window_spans_two_aac_tracks(self):
        import math
        from recording_content import LEAD_IN, SHORT
        # Only the last right microphone window is silent in this decode.
        samples = [0.0] * (2 * LEAD_IN)
        for n in range(97 * SHORT):
            samples.extend([0.0, 0.1 * math.sin(2 * math.pi * 440 * n / 48000) if n < 96 * SHORT else 0.0])
        review = dict(windows=97, weak=dict(independent=[[0, 0], [0, 1]]))
        row, = weak_bins(review, dict(independent=samples), [47 * 1024, 1024])
        self.assertEqual((row["start"], row["source"], row["side"]), (46080, "microphone", "right"))
        self.assertEqual(row["files"], [dict(file="00001.mp4", start=47680, frames=448),
                                        dict(file="00002.mp4", start=0, frames=32)])
        review["weak"]["independent"][1][1] = 2
        with self.assertRaisesRegex(ValueError, "positions"):
            weak_bins(review, dict(independent=samples), [47 * 1024, 1024])
