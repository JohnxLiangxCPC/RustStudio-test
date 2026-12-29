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
