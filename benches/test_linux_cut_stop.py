"""Regression checks for the explicit stop and the MP4 publication boundary."""
from io import BytesIO, StringIO
from pathlib import Path
import tempfile
import unittest

from segment_tools import verify_stop
from linux_cut_stop import check_request, prefix, reconcile_cut, stop_and_verify


def report(profile="720p30", submitted=63, samples=100800, files=3):
    return (f"PipeWire {profile}: {submitted} output frames, 0 repeated,\n"
            f"Source pictures: {submitted} submitted, repeats 0\n"
            f"take: {files} completed MP4 segment(s) (openh264enc, voaacenc)\n"
            f"system: {samples}/{samples} aligned frames, missing 0,\n"
            f"microphone: {samples}/{samples} aligned frames, missing 0,\n"
            "Both inputs missing: 0 stereo frames\nStop to final MP4: 150.024 ms\n")


def tracks(video=(30, 30, 4), audio=(47, 47, 6)):
    return [dict(video_packets=v, audio_packets=a) for v, a in zip(video, audio, strict=True)]


class CutStop(unittest.TestCase):
    def test_two_cuts(self):
        result = reconcile_cut("720p30", 2, report(), tracks(), 63)
        self.assertEqual(result["aac_carry_frames"], [128, 256, 0])
        self.assertEqual(result["reported_stop_us"], 150024)

    def test_external_clock(self):
        result = reconcile_cut("720p30", 2, report(), tracks(), 63)
        verify_stop(result, 150_023_001)
        verify_stop(result, 5_000_000_000)
        for elapsed in (150_023_000, 5_000_000_001):
            with self.subTest(elapsed=elapsed), self.assertRaises(ValueError):
                verify_stop(result, elapsed)

    def test_60_fps_lead(self):
        result = reconcile_cut("1080p60", 1, report("1080p60", 60, 48000, 2),
                               tracks((60, 2), (47, 2)), 60)
        self.assertEqual(result["aac_carry_frames"], [128, 576])

    def test_wrong_ownership(self):
        for audio in [(46, 48, 6), (48, 46, 6), (47, 47, 7), (47, 47, 5), (47, 47, 0)]:
            with self.subTest(audio=audio), self.assertRaises(ValueError):
                reconcile_cut("720p30", 2, report(), tracks(audio=audio), 63)

    def test_wrong_rotation(self):
        for video in [(29, 31, 4), (30, 30, 0), (30, 30, 30), (30, 30, 5)]:
            with self.subTest(video=video), self.assertRaises(ValueError):
                reconcile_cut("720p30", 2, report(), tracks(video=video), 63)
        with self.assertRaises(ValueError):
            reconcile_cut("720p30", 1, report(), tracks(), 63)

    def test_incomplete_or_inconsistent_report(self):
        for text in (report(files=2), report(samples=100799), report(submitted=64),
                     report().replace("Source pictures", "omitted"),
                     report().replace("150.024", "5000.001"), report().split("Stop to")[0],
                     report() + "[OpenH264] Error: EncodeFrame(), cmInitParaError\n"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                reconcile_cut("720p30", 2, text, tracks(), 63)

    def test_isolated_request(self):
        row = dict(profile="720p30", stage="playback", stop_cut=1, delay_ms=0)
        check_request(row, 30)
        for extra in (dict(stop_cut=True), dict(stop_cut=3), dict(delay_ms=-1),
                      dict(delay_ms=501), dict(profile="720p60"), dict(aac_edits=True)):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                check_request(row | extra, 30)

    def test_inventory(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / "00001.mp4").write_bytes(b"saved")
            partial = folder / "00002.partial.mp4"
            partial.touch()
            saved = prefix(folder, 1)
            with self.assertRaises(ValueError):
                prefix(folder, 1, stopped=True)
            partial.rename(folder / "00002.mp4")
            self.assertEqual(prefix(folder, 1, stopped=True), saved)
            partial.touch()
            with self.assertRaises(ValueError):
                prefix(folder, 1, stopped=True)

    def test_rewritten_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            first = folder / "00001.mp4"
            first.write_bytes(b"saved")
            partial = folder / "00002.partial.mp4"
            partial.touch()

            class Recorder:
                stdin = BytesIO()

                def wait(self, timeout):
                    first.write_bytes(b"other")
                    partial.rename(folder / "00002.mp4")
                    return 0

            with self.assertRaisesRegex(ValueError, "prefix changed"):
                stop_and_verify(dict(stop_cut=1, delay_ms=0), folder, Recorder(), StringIO(),
                                lambda read: self.assertTrue(read()), None)
            self.assertEqual(Recorder.stdin.getvalue(), b"\n")


class EditedStop(unittest.TestCase):
    def test_report_and_history_match_the_actual_cut(self):
        summary = report(submitted=42, samples=67200, files=2)
        edits = ("Linux AAC edits: 68800 stereo frames at 48000 Hz including lead-in. "
                 "Last file 00002.mp4 presents 20800 frames. Use a player that supports MP4 edit lists.\n")
        parts = tracks((30, 13), (47, 21))
        parts[0].update(leading=0, padding=128)
        parts[1].update(leading=2944, padding=832)

        def check(text):
            return reconcile_cut("720p30", 1, text, parts, 42, edited=True)

        result = check(summary + edits)
        self.assertEqual(result["reported_aac_edits"]["frames"], 68800)
        with self.assertRaisesRegex(ValueError, "edit report"):
            check(summary)
        with self.assertRaises(ValueError):
            check(summary + edits.replace("20800", "21632"))
        parts[1]["leading"] = 3072
        with self.assertRaisesRegex(ValueError, "ownership"):
            check(summary + edits)

    def test_third_file_uses_cumulative_carry(self):
        text = report() + ("Linux AAC edits: 102400 stereo frames at 48000 Hz including lead-in. "
                           "Last file 00003.mp4 presents 6400 frames. Use a player that supports MP4 edit lists.\n")
        parts = tracks()
        for part, leading, pad in zip(parts, (0, 2944, 2816), (128, 256, 0), strict=True):
            part.update(leading=leading, padding=pad)
        result = reconcile_cut("720p30", 2, text, parts, 63, edited=True)
        self.assertEqual(result["aac_carry_frames"], [128, 256, 0])
        parts[-1]["leading"] = 2944
        with self.assertRaisesRegex(ValueError, "ownership"):
            reconcile_cut("720p30", 2, text, parts, 63, edited=True)
