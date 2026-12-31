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

    def test_interrupted_tail_uses_combined_duration_and_local_packet_end(self):
        for fps in (30, 60):
            done, failed = self.reports(fps)
            verify, log, media, edits, _ = failed
            media = dict(media, audio_packets=94, audio_packets_by_file=[47, 47])
            del media["aac_leading_frames"]
            tail = ("Published AAC extends 256 stereo frames beyond the combined video duration. "
                    "Before sharing, review audio frames 47872..48128 of 00002.mp4 (48000 Hz, end excluded).")
            self.assertNotIn("reported_aac_tail", verify(log, media))
            self.assertEqual(verify(log+tail, media)["reported_aac_tail"],
                             dict(frames=256, last_file="00002.mp4", start=47872, end=48128))
            for bad in (tail.replace("47872", "48000"), tail.replace("48128", "96256"),
                        tail.replace("256 stereo", "128 stereo"), tail.replace("00002", "00003"),
                        tail+"\n"+tail, edits+"\n"+tail, tail[:20]):
                with self.assertRaises(ValueError):
                    verify(log+bad, media)
            for change in (dict(audio_packets_by_file=[48, 46]), dict(audio_packets_by_file=[]),
                           dict(audio_packets=93), dict(aac_leading_frames=0),
                           dict(audio_packets=95, audio_packets_by_file=[47, 48])):
                with self.assertRaises(ValueError):
                    verify(log+tail, dict(media, **change))
            check, text, complete, _, _ = done
            with self.assertRaises(ValueError):
                check(text+tail, complete)

    def test_exact_decode_window_belongs_to_last_published_file(self):
        from segment_tools import verify_edit_line
        for lengths, start in [([48_000], 0), ([48_000, 1600], 2944),
                               ([14_401_600, 14_400_000], 2112),
                               ([14_401_600, 14_400_000, 576_000], 2624),
                               ([96_000, 48_384, 800], 3072)]:
            total = sum(lengths)
            old = line(total, len(lengths), lengths[-1])
            window = f"{start}..{start+lengths[-1]}"
            text = old.replace("Use a player", f"For a full AAC decode without edits, keep frames {window} "
                               "(zero-based, end excluded). Use a player")
            self.assertEqual(verify_edit_line(text, lengths), total)
            for bad in (f"0{window}", f"{start+1}..{start+1+lengths[-1]}",
                        f"{start}..{start+lengths[-1]-1}"):
                with self.assertRaises(ValueError):
                    verify_edit_line(text.replace(window, bad), lengths)

    def test_lite_window_must_match_actual_edit(self):
        from retry_edits import presentation
        edits = [dict(frames=48_000, leading=0, seeks=4, peak=0),
                 dict(frames=1600, leading=2944, seeks=4, peak=0)]
        old = line(49600, 2, 1600)
        text = old.replace("Use a player", "For a full AAC decode without edits, keep frames "
                           "2944..4544 (zero-based, end excluded). Use a player")
        self.assertNotIn("last_window", presentation(old, edits))
        self.assertEqual(presentation(text, edits)["last_window"], [2944, 4544])
        edits[-1]["leading"] = 3072
        with self.assertRaisesRegex(ValueError, "differs from MP4 edit"):
            presentation(text, edits)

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
