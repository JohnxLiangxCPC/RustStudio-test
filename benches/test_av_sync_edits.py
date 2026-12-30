"""Linux edit-list coverage for the flash and stereo pulse verifier."""
from dataclasses import replace
import unittest

from av_sync import Timeline
from macos_segments import Part
from windows_segments import Part as Plain


class EditedSync(unittest.TestCase):
    def test_every_remainder_and_packet_aligned_cut(self):
        for fps in (30, 60):
            timeline = Timeline("linux", 12, 1, fps=fps, aac_edits=True)
            for index in range(12):
                start = 48000 * index
                lead = 3072 - (-start % 1024) if index else 0
                pad = (-(start + 48000)) % 1024
                part = Part(f"720p{fps}", fps, (lead + 48000 + pad) // 1024, lead, pad,
                            (index,) * 3, (index + 1,) * 3)
                self.assertEqual(timeline.append(part, False), (48000, pad))
            last = Part(f"720p{fps}", fps // 30, 5, 2560, 960, (12,) * 3, ())
            self.assertEqual(timeline.append(last, True), (1600, 960))
            self.assertEqual(timeline.edits[8]["leading"], 3072)
            self.assertEqual(timeline.samples, 12 * 48000 + 1600)
            self.assertEqual(timeline.presentation(timeline.starts), timeline.starts)

    def test_reject_missing_edits_changed_history_and_bad_coverage(self):
        clock = Timeline("linux", 12, 1, aac_edits=True)
        first = Part("720p30", 30, 47, 0, 128, (), ("a", "b", "c"))
        for bad in (Plain("720p30", 30, 47), replace(first, leading=1024),
                    replace(first, packets=46), replace(first, padding=1152, packets=48)):
            with self.assertRaises(ValueError):
                clock.append(bad, False)
        clock.append(first, False)
        follow = Part("720p30", 30, 50, 2944, 256, first.suffix, ())
        for bad in (replace(follow, leading=2943), replace(follow, prefix=("a", "b", "x"))):
            with self.assertRaisesRegex(ValueError, "history"):
                clock.append(bad, False)
        self.assertEqual(clock.append(follow, False), (48000, 256))

    def test_explicit_linux_only(self):
        for platform in ("windows", "macos"):
            with self.assertRaisesRegex(ValueError, "Linux"):
                Timeline(platform, 12, 1, aac_edits=True)
        with self.assertRaisesRegex(ValueError, "Linux"):
            Timeline("linux", 12, 1).append(Part("720p30", 30, 47, 0, 128, (), ()), False)

    def test_stream_reads_the_joined_aac_file_from_stdin(self):
        import sys
        import tempfile
        from segment_tools import stream_output

        data = b"\xff\xf1\x00\n"
        with tempfile.TemporaryFile() as source:
            source.write(data)
            source.seek(0)
            command = [sys.executable, "-c", "import sys;sys.stdout.buffer.write(sys.stdin.buffer.read())"]
            with stream_output(command, text=False, stdin=source) as out:
                self.assertEqual(out.read(), data)
