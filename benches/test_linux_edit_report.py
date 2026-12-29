"""Linux AAC edit summaries must describe the confirmed presentation in one directory."""
import unittest

from linux_segments import reconcile
from segment_tools import match_failure


def line(total, file, last):
    return (f"Linux AAC edits: {total} stereo frames at 48000 Hz including lead-in. "
            f"Last file {file:05d}.mp4 presents {last} frames. "
            "Use a player that supports MP4 edit lists.")


class EditReport(unittest.TestCase):
    def reports(self, fps):
        profile = f"720p{fps}"
        done = (f"PipeWire {profile}: {2*fps} output frames, 0 repeated,\n"
                "output: 3 completed MP4 segment(s) (openh264enc, voaacenc)\n"
                "system: 96000/96000 aligned frames, missing 0,\n"
                "microphone: 96000/96000 aligned frames, missing 0,\n"
                "Both inputs missing: 0 stereo frames\n")
        counts = [fps, fps, fps//30]
        media = dict(profile=profile, interrupted=False, segments=3, frames=sum(counts),
                     captured_frames=2*fps, video_frames_by_file=counts, aac_leading_frames=0)
        yield reconcile, done, media, line(97600, 3, 1600), 1600

        failed = (f"Published video {profile} segments=2 duration_ms=2000\n"
                  "Recording directory: interrupted\n"
                  "Published MP4 files: 00001.mp4 through 00002.mp4\n"
                  "MP4 segment 3 incomplete while writing 00003.mp4. "
                  "00003.partial.mp4 may be unplayable.\n")
        media = dict(media, interrupted=True, segments=2, frames=2*fps, captured_frames=2*fps-fps//30,
                     video_frames_by_file=counts[:2], partial="00003.partial.mp4")
        yield (lambda text, result: match_failure(text, result, platform="Linux")), failed, media, \
            line(96000, 2, 48000), 48000

    def test_synced_partial_never_extends_the_published_mix(self):
        phase = ("MP4 segment 3 failed while publishing 00003.mp4. 00003.partial.mp4 was finalized "
                 "and synced. Verify it before copying to a new filename.\n")
        row = ("Published mix (48000 Hz, end excluded): 0..94400 of 96000 stereo frames, "
               "1600 after the published range\n")
        for fps in (30, 60):
            _, (verify, log, media, summary, _) = self.reports(fps)
            base = log.split("MP4 segment 3")[0] + f"Source pictures: {fps*2} submitted, repeats 0\n"
            text = base + phase + row + summary
            evidence = verify(text, media)
            self.assertEqual(evidence["reported_partial_phase"], "publishing")
            self.assertEqual(evidence["reported_mix_range"],
                             dict(start=0, end=94400, mixed_frames=96000, tail_frames=1600))
            self.assertNotIn("reported_mix_range", verify(log, media))
            for bad in (text+"\n"+row, text.replace("0..94400", "0..96000").replace("1600 after", "0 after"),
                        text.replace("1600 after", "1599 after"), text.replace("0..94400", "1..94401"),
                        text.replace("of 96000", "of 100800").replace("1600 after", "6400 after"),
                        text.replace("00003.partial", "00004.partial"), text.replace("was finalized", "may be finalized"),
                        text.replace("stereo frames,", "frames,"), text.replace("0..94400", "0..094400"),
                        text.replace("0..94400", "0..94400\n"), text.replace(phase, phase*2)):
                with self.subTest(fps=fps, bad=bad), self.assertRaises(ValueError):
                    verify(bad, media)

    def test_conflicting_final_filename_is_not_a_published_successor(self):
        from pathlib import Path
        import tempfile
        from segment_tools import inventory

        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            first = root / "00001.mp4"
            pending = root / "00002.partial.mp4"
            first.touch()
            pending.touch()
            self.assertEqual(inventory(root, True), ([first], pending))
            (root / "00002.mp4").write_bytes(b"existing")
            with self.assertRaises(ValueError):
                inventory(root, True)

    def test_saved_mix_and_gap_report_must_agree_even_for_an_open_file(self):
        _, (verify, log, media, _, _) = self.reports(30)
        mix = """Interrupted mix (48 kHz, before volume). May include unsaved audio.
System missing 480 frames (10 ms), longest 10 ms at 00:00:01.950
Interrupted input coverage: 96000 mixed, 0 preroll, 480 incomplete, longest 480 from 93600 at 48000 Hz
"""
        row = ("Published mix (48000 Hz, end excluded): 0..94400 of 96000 stereo frames, "
               "1600 after the published range\n")
        data = dict(media, audio_packets_by_file=[47, 47])
        evidence = verify(log + row + mix, data)
        self.assertEqual(evidence["reported_mix_range"]["mixed_frames"], 96000)
        with self.assertRaisesRegex(ValueError, "interrupted input coverage"):
            verify(log + row + mix.replace("96000 mixed", "96480 mixed"), data)

    def test_lite_copied_ranges_belong_to_their_own_failure_and_video(self):
        from segment_tools import lite_retry_mix_ranges

        def copied(total):
            return (f"Lite copied Published mix (48000 Hz, end excluded): 0..46400 of {total} stereo frames, "
                    f"{total-46400} after the published range\n")

        def loss(total):
            return ("Interrupted mix (48 kHz, before volume). May include unsaved audio.\n"
                    "Microphone missing 480 frames (10 ms), longest 10 ms at 00:00:00.500\n"
                    f"Interrupted input coverage: {total} mixed, 0 preroll, 480 incomplete, "
                    "longest 480 from 24000 at 48000 Hz\n")

        a, b = copied(73920), copied(81120)
        one, two = loss(73920), loss(81120)
        check = lite_retry_mix_ranges
        self.assertIsNone(check(one, "", two, 30, 30))
        pair = check(a+one, b, two, 30, 30)
        self.assertEqual([r["tail_frames"] for r in pair], [27520, 34720])
        for first, retry, failure in [(a+one, "", two), (one, b, two), (a+one, b+b, two),
                                      (b+one, a, two), (a+one, a, two), (a+one, b, two+b),
                                      (a+one, b, ""), (a+one, b.replace("34720", "34721"), two)]:
            with self.assertRaises(ValueError):
                check(first, retry, failure, 30, 30)
        for old, new in [(29, 30), (30, 31)]:
            with self.assertRaises(ValueError):
                check(a+one, b, two, old, new)

    def test_mix_preroll_and_coverage_share_one_clock(self):
        from segment_tools import published_mix_range
        media = dict(profile="720p30", frames=30)
        line = ("Published mix (48000 Hz, end excluded): 120..48120 of 48480 stereo frames, "
                "360 after the published range")
        coverage = dict(mixed_frames=48480, preroll_frames=120)
        self.assertEqual(published_mix_range(line, media, "macOS", coverage=coverage)["start"], 120)
        windows = line.replace("120..48120", "0..48000").replace("360 after", "480 after")
        self.assertEqual(published_mix_range(windows, media, "Windows")["end"], 48000)
        for platform, mix in (("Windows", coverage), ("macOS", dict(coverage, mixed_frames=48960)),
                              ("macOS", dict(coverage, preroll_frames=0))):
            with self.assertRaises(ValueError):
                published_mix_range(line, media, platform, coverage=mix)

    def test_edited_or_legacy_report(self):
        for fps in (30, 60):
            for verify, log, media, summary, last in self.reports(fps):
                with self.subTest(fps=fps, interrupted=media["interrupted"]):
                    self.assertNotIn("reported_aac_edits", verify(log, media))
                    evidence = verify(log+summary, media)["reported_aac_edits"]
                    self.assertEqual(evidence["frames"], media["frames"]*(48000//fps))
                    self.assertEqual(evidence["last_file"], f'{media["segments"]:05d}.mp4')
                    self.assertEqual(evidence["last_frames"], last)

    def test_mixed_attempts_wrong_lengths_and_unedited_files(self):
        for verify, log, media, summary, last in self.reports(60):
            for bad in (summary+"\n"+summary, summary.split(" presents")[0],
                        summary.replace(f"presents {last}", "presents 1344"),
                        summary.replace("48000 Hz", "44100 Hz"),
                        line(97600, 3, 1600) if media["interrupted"] else line(96000, 2, 48000)):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    verify(log+bad, media)
            for change in (dict(aac_leading_frames=None), dict(aac_leading_frames=1024),
                           dict(video_frames_by_file=[]), dict(video_frames_by_file=[59, 60])):
                with self.assertRaises(ValueError):
                    verify(log+summary, dict(media, **change))


if __name__ == "__main__":
    unittest.main()


from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from segment_tools import lite_retry_mix_ranges


MIC_STALL = "PipeWire microphone stopped delivering audio"
# Only exercise report parsing here. The separate live job handles native media.
verify_original_take = verify_retained_segment = interrupted_mix = publication_duration = verify_interruption = None


def split_lite_attempts(output):
    first, marker, second = output.partition("\nLite finished first attempt.\n")
    if (not marker or marker in second or first.count("Lite first failure: ") != 1
            or "Lite first failure: " in second or "Lite saved " in first):
        raise ValueError("expected a single Lite retry boundary")
    return first, second


def verify_lite_double_loss(folder, replacement, output, error, original):
    before, marker, failure = output.partition("Lite second failure: ")
    first, retry = split_lite_attempts(before)
    directories = [line for line in failure.splitlines() if line.startswith("Recording directory: ")]
    if (not marker or marker in failure or not failure.startswith(MIC_STALL)
            or "Lite saved " in output or "Lite retry saved in " in output
            or directories != [f"Recording directory: {replacement}"]
            or folder == replacement or set(folder.parent.iterdir()) != {folder, replacement}):
        raise ValueError("unexpected Lite second microphone failure")
    previous = verify_original_take(folder, before, error, original, "lite-retry-loss")
    interrupted_mix(failure, "lite-retry-loss")
    publication_duration(failure, "720p30", 1, 30)
    current = verify_retained_segment(replacement)
    verify_interruption(replacement, "720p30", failure, microphone=True)
    lite_retry_mix_ranges(first, retry, failure, previous[0]["video_packets"], current[0]["video_packets"])
    print("Lite preserved both failure reports and playable microphone interruptions.")


class PairedClipboard(unittest.TestCase):
    def test_two_lite_losses_must_keep_distinct_directories_and_reports(self):
        with (TemporaryDirectory() as root, patch("test_linux_edit_report.verify_original_take") as check_old,
              patch("test_linux_edit_report.verify_retained_segment") as decode, patch("test_linux_edit_report.interrupted_mix"),
              patch("test_linux_edit_report.publication_duration"), patch("test_linux_edit_report.verify_interruption") as check_new):
            old = Path(root) / "first"
            new = Path(root) / "second"
            old.mkdir()
            new.mkdir()
            check_old.return_value = decode.return_value = [dict(video_packets=30)]
            first = "Lite first failure: interrupted\nLite finished first attempt.\nLite retained earlier\n"
            second = f"PipeWire microphone stopped delivering audio\nRecording directory: {new}\n"
            output = first + "Lite second failure: " + second
            verify_lite_double_loss(old, new, output, "workers", {})
            check_old.assert_called_once_with(old, first, "workers", {}, "lite-retry-loss")
            check_new.assert_called_once_with(new, "720p30", second, microphone=True)
            copied = ("Lite copied Published mix (48000 Hz, end excluded): 0..46400 of 73920 stereo frames, "
                      "27520 after the published range\n")
            details = ("Interrupted mix (48 kHz, before volume). May include unsaved audio.\n"
                       "Microphone missing 480 frames (10 ms), longest 10 ms at 00:00:00.500\n"
                       "Interrupted input coverage: 73920 mixed, 0 preroll, 480 incomplete, "
                       "longest 480 from 24000 at 48000 Hz\n")
            retry = copied.replace("73920", "81120").replace("27520", "34720")
            paired = (copied+first.replace("interrupted\n", "interrupted\n"+details)+retry
                      +"Lite second failure: "+second+details.replace("73920", "81120"))
            verify_lite_double_loss(old, new, paired, "workers", {})
            for bad in (paired.replace(retry, copied), paired.replace(copied, ""), paired.replace(retry, "")):
                with self.assertRaises(ValueError):
                    verify_lite_double_loss(old, new, bad, "workers", {})

            for invalid in (first, output.replace(str(new), str(old)), output + second,
                            output + "Lite saved 36 frames\n", output.replace("microphone", "video")):
                with self.assertRaises(ValueError):
                    verify_lite_double_loss(old, new, invalid, "workers", {})
