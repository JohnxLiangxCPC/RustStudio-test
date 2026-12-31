from pathlib import Path
import unittest
from unittest.mock import patch

import lite_pictures


class SavedTake(unittest.TestCase):
    report = """Saved take  ·  720p30  ·  Microsoft H.264 (software) + AAC
Source pictures: 6 submitted, repeats 2, longest 2 from frame 2
Preview updates skipped  ·  1 for encoder backlog (1 early), 1 for deadlines"""

    timing = "Slowest MP4 finalization: segment 1 took 3.456 ms (trailer 1.000, sync 2.400, publication 0.056 ms)\n"

    @patch("lite_pictures.windows_segments.verify")
    @patch("lite_pictures.macos_segments.verify")
    def test_optional_cadence_before_finalization(self, mac, win):
        win.return_value = mac.return_value = dict(profile="720p30", frames=6, segments=1, video_frames_by_file=[6])
        line = "Picture cadence  ·  4 new selections in 6 submitted frames (20.00/s at 30 fps)  ·  Repeat runs 1\n"
        text = self.report.replace("Preview updates", line + self.timing + "Preview updates")
        apple = text.replace("Microsoft H.264 (software) + AAC", "VideoToolbox (hardware) + Apple AAC")
        apple = apple.replace("1 for encoder backlog (1 early)", "0 for encoder backlog (0 early)")
        for data in (text, apple):
            result = lite_pictures.verify(Path("folder"), data)
            self.assertEqual(result["reported_source_pictures"]["cadence"],
                             dict(new_selections=4, runs=1, spacing=None))
            for bad in (data.replace("20.00", "21.00"), data.replace(line, line*2),
                        data.replace(line+self.timing, self.timing+line)):
                with self.assertRaises(ValueError):
                    lite_pictures.verify(Path("folder"), bad)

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

        recovery = "Encoder queue recovered on 1 intervals, longest retry 43.217 ms\n"
        with self.assertRaisesRegex(ValueError, "queue recovery"):
            check(recovery + worker)
        inspect.return_value.update(captured_frames=13, video_frames_by_file=[14])
        long = text.replace("12 submitted", "13 submitted").replace(
            "Preview updates", recovery + worker.replace("12 frames", "13 frames").replace("0 of 1", "0 of 2")
            + wait + self.timing + "Preview updates")
        self.assertEqual(lite_pictures.verify(Path("folder"), long)["queue_recovery"],
                         dict(intervals=1, longest_ms=43.217))
        for invalid in (long.replace(recovery, recovery * 2), long.replace("43.217", "100.001"),
                        long.replace("1 intervals", "2 intervals")):
            with self.assertRaises(ValueError):
                lite_pictures.verify(Path("folder"), invalid)

    @patch("lite_pictures.linux_segments.verify", create=True)
    def test_linux_lead_is_excluded_from_worker_and_source_counts(self, inspect):
        inspect.return_value = dict(profile="720p30", captured_frames=6, segments=1, video_frames_by_file=[7])
        worker = """Encoder worker: 6 frames, mean 5.000 ms, 0 over 1/30 s, max queue wait 1.000 ms, slowest frame 0 took 5.000 ms (H.264 3.000, AAC 1.000, output 1.000 ms)
Encoder residence: 0 over 100 ms, peak 6.000 ms on frame 0 (queue 1.000, work 5.000 ms)
Encoder p95 upper bounds: queue 1.000 ms, H.264 3.000 ms, work 5.000 ms, residence 6.000 ms
OpenH264 on frame 0: timing unavailable"""
        text = self.report.replace("Microsoft H.264 (software) + AAC", "OpenH264 (software) + VisualOn AAC")
        text = text.replace("Preview updates", worker + "\nPreview updates")
        result = lite_pictures.verify(Path("folder"), text)
        self.assertEqual(result["reported_source_pictures"]["longest"]["files"][0]["start"], 3)
        self.assertTrue(result["encoder_timing"]["probe_unavailable"])
        line = "Picture cadence  ·  4 new selections in 6 submitted frames (20.00/s at 30 fps)  ·  Repeat runs 1\n"
        update = lite_pictures.verify(Path("folder"), text.replace(worker, line+worker))
        self.assertEqual(update["reported_source_pictures"]["cadence"]["new_selections"], 4)
        self.assertEqual(update["encoder_timing"], result["encoder_timing"])
        sync = "MP4 sync during drain: segments 1, total 2.400 ms, peak 2.400 ms on segment 1\n"
        timed = text.replace("Preview updates", sync + self.timing + "Preview updates")
        self.assertEqual(lite_pictures.verify(Path("folder"), timed)["syncs"]["drain"]["peak_us"], 2400)
        for bad in (timed.replace("drain", "encoding"), timed.replace(sync, sync*2),
                    timed.replace("peak 2.400", "peak 2.401"), timed.replace(self.timing, "")):
            with self.assertRaises(ValueError):
                lite_pictures.verify(Path("folder"), bad)
        edited = ("Linux AAC edits: 11200 stereo frames at 48000 Hz including lead-in. "
                  "Last file 00001.mp4 presents 11200 frames. For a full AAC decode without edits, "
                  "keep frames 0..11200 (zero-based, end excluded). Use a player that supports MP4 edit lists.\n")
        with_edits = timed.replace("Preview updates", edited + "Preview updates")
        inspect.return_value.update(aac_leading_frames=0, frames=7)
        result = lite_pictures.verify(Path("folder"), with_edits)
        self.assertTrue(inspect.call_args.kwargs["aac_edits"])
        self.assertEqual(result["reported_aac_edits"]["last_frames"], 11200)
        with self.assertRaises(ValueError):
            lite_pictures.verify(Path("folder"), with_edits.replace("0..11200", "1..11200"))
        with self.assertRaises(ValueError):
            lite_pictures.verify(Path("folder"), text.replace(
                "Preview updates", "OpenH264 runnable wait: frame 0 0 ns, window 0-11 1 ns\nPreview updates"))
        for invalid in [text.replace("6 frames", "7 frames"), text.replace("frame 0: timing", "frame 1: timing"),
                        text.replace("OpenH264 on", "vah264enc on"), text.replace("Encoder residence:", "excess")]:
            with self.assertRaises(ValueError):
                lite_pictures.verify(Path("folder"), invalid)
        hardware = text.replace("OpenH264 (software)", "vah264enc (hardware)").replace(
            "OpenH264 on frame 0: timing unavailable", "vah264enc on frame 0: appsrc to appsink, including driver waits")
        self.assertEqual(lite_pictures.verify(Path("folder"), hardware)["encoder_timing"]["frames"], 6)
