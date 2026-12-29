from pathlib import Path
import unittest
from unittest.mock import patch

import lite_pictures


class SavedTake(unittest.TestCase):
    report = """Saved take  ·  720p30  ·  Microsoft H.264 (software) + AAC
Source pictures: 6 submitted, repeats 2, longest 2 from frame 2
Preview updates skipped  ·  1 for encoder backlog (1 early), 1 for deadlines"""

    timing = "Slowest MP4 finalization: segment 1 took 3.456 ms (trailer 1.000, sync 2.400, publication 0.056 ms)\n"

    @patch("lite_pictures.linux_segments.verify", create=True)
    def test_traced_lite_take_validates_the_optional_scheduler_row(self, inspect):
        inspect.return_value = dict(profile="720p30", captured_frames=12, segments=1, video_frames_by_file=[13])
        text = self.report.replace("Microsoft H.264 (software) + AAC", "OpenH264 (software) + VisualOn AAC")
        text = text.replace("6 submitted", "12 submitted")
        worker = """Encoder worker: 12 frames, mean 5.000 ms, 0 over 1/30 s, max queue wait 1.000 ms, slowest frame 0 took 5.000 ms (H.264 3.000, AAC 1.000, output 1.000 ms)
Encoder residence: 0 over 100 ms, peak 6.000 ms on frame 0 (queue 1.000, work 5.000 ms)
Encoder p95 upper bounds: queue 1.000 ms, H.264 3.000 ms, work 5.000 ms, residence 6.000 ms
Encoder windows: 0 of 1 over 400 ms, frames 0-11 took 60.000 ms (H.264 36.000, AAC 12.000, output 12.000 ms)
OpenH264 window 0-11: 24.000 ms elapsed, 18.000 ms streaming thread CPU
OpenH264 on frame 0: 2.000 ms elapsed, 1.500 ms streaming thread CPU
"""
        wait = "OpenH264 runnable wait: frame 0 12 ns, window 0-11 60 ns\n"

        def check(data):
            report = text.replace("Preview updates", data + "Preview updates")
            return lite_pictures.verify(Path("folder"), report)["encoder_timing"]

        self.assertNotIn("runqueue_wait_ns", check(worker))
        self.assertEqual(check(worker + wait)["runqueue_wait_ns"], dict(slowest_frame=12, peak_window=60))
        self.assertEqual(check(worker + wait + self.timing)["frames"], 12)
        stages = "Residence stages: frame 0 (H.264 3.000, AAC 1.000, output 1.000 ms)\n"
        self.assertEqual(check(worker + stages + wait + self.timing)["residence"]["stages_ms"],
                         dict(video=3, audio=1, output=1))
        with self.assertRaisesRegex(ValueError, "mismatched"):
            check(worker + wait + stages)
        with self.assertRaisesRegex(ValueError, "Misplaced"):
            check(worker + self.timing + wait)
        missing = worker.replace("24.000 ms elapsed, 18.000 ms streaming thread CPU", "timing unavailable")
        missing = missing.replace("2.000 ms elapsed, 1.500 ms streaming thread CPU", "timing unavailable")
        with self.assertRaisesRegex(ValueError, "runnable wait"):
            check(missing + wait.replace("60 ns", "unavailable"))
        for bad in [wait + worker, worker + wait * 2, worker + wait.replace("12 ns", "61 ns"),
                    worker + wait.replace("0-11", "1-12"), worker + wait.replace("frame 0", "frame 1")]:
            with self.assertRaises(ValueError):
                check(bad)
