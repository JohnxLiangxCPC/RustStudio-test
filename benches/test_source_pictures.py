"""Video selection is evidenced by capture reports, never by identical pixels."""
from itertools import product
import re
import unittest

from segment_tools import source_pictures


class SourcePictures(unittest.TestCase):
    def test_cadence_uses_submissions_even_if_the_repeat_was_not_saved(self):
        result = dict(profile="720p60", captured_frames=55, interrupted=True, video_frames_by_file=[57])
        text = ("Source pictures: 68 submitted, repeats 5, longest 4 from frame 56\n"
                "Picture cadence  ·  63 new selections in 68 submitted frames (55.59/s at 60 fps)  ·  "
                "Repeat runs 2, starts 10 frames apart")
        pictures = source_pictures(text, result, platform="Linux", partial=True)["reported_source_pictures"]
        self.assertEqual(pictures["longest"]["files"], [])
        self.assertEqual(pictures["cadence"], dict(new_selections=63, runs=2, spacing=[10, 10]))
        for bad in (text.replace("runs 2", "runs 3"), text.replace("60 fps", "30 fps"),
                    text.splitlines()[1], text.replace("55.59", "55.58")):
            with self.assertRaises(ValueError):
                source_pictures(bad, result, platform="Linux", partial=True)

    def test_all_short_repeat_sequences_preserve_valid_cadence(self):
        for n in range(2, 11):
            for tail in product("01", repeat=n-1):
                bits = "0" + "".join(tail)
                runs = list(re.finditer("1+", bits))
                if not runs:
                    continue
                longest = max(runs, key=lambda r: len(r[0]))
                fresh = bits.count("0")
                unit = "selection" if fresh == 1 else "selections"
                text = (f"Source pictures: {n} submitted, repeats {n-fresh}, "
                        f"longest {len(longest[0])} from frame {longest.start()}\n"
                        f"Picture cadence  ·  {fresh} new {unit} in {n} submitted frames "
                        f"({fresh*30/n:.2f}/s at 30 fps)  ·  Repeat runs {len(runs)}")
                gaps = [b.start()-a.start() for a, b in zip(runs, runs[1:])]
                if gaps:
                    width = "–".join(map(str, sorted({min(gaps), max(gaps)})))
                    text += f", starts {width} frames apart"
                result = source_pictures(text, dict(frames=n, profile="720p30"))
                self.assertEqual(result["reported_source_pictures"]["cadence"]["runs"], len(runs))

    def test_all_short_sequences_and_first_longest_ties(self):
        for n in range(1, 10):
            possible = set()
            for tail in product("01", repeat=n - 1):
                # One means reuse. The first picture cannot be a repeat.
                sequence = "0" + "".join(tail)
                peak = max(re.finditer("1+", sequence), key=lambda r: len(r[0]), default=None)
                if peak:
                    possible.add((sequence.count("1"), len(peak[0]), peak.start()))
            result = dict(frames=n)
            prefix = f"Source pictures: {n} submitted, repeats "
            self.assertEqual(source_pictures(prefix + "0", result)["reported_source_pictures"]["repeats"], 0)
            for values in product(range(1, n + 1), range(1, n + 1), range(n + 1)):
                total, length, start = values
                row = prefix + f"{total}, longest {length} from frame {start}"
                if values in possible:
                    self.assertEqual(source_pictures(row, result)["reported_source_pictures"]["repeats"], total)
                else:
                    with self.assertRaises(ValueError, msg=row):
                        source_pictures(row, result)

    def test_partial_output_never_locates_unpublished_frames(self):
        result = dict(profile="720p60", interrupted=True, captured_frames=58, video_frames_by_file=[60])
        row = "Source pictures: 68 submitted, repeats 5, longest 4 from frame 56"

        def files(text, slot=68):
            report = source_pictures(text, result, platform="Linux", partial=True, retry=dict(slot=slot))
            return report["reported_source_pictures"]["longest"]["files"]

        self.assertEqual(files(row), [dict(file="00001.mp4", start=58, frames=2)])
        self.assertEqual(files(row.replace("frame 56", "frame 58")), [])
        with self.assertRaises(ValueError):
            files(row, slot=69)
        with self.assertRaises(ValueError):
            source_pictures(row, result, platform="Linux")

    def test_reject_contradictory_malformed_or_impossible_rows(self):
        result = dict(profile="720p30", interrupted=False, captured_frames=60)
        summary = "PipeWire 720p30: 60 output frames, 29 repeated, 0 capture queue drops\n"
        row = "Source pictures: 60 submitted, repeats 29, longest 29 from frame 1"
        source_pictures(summary + row, result, platform="Linux")
        for bad in [row + "\n" + row, row + " extra", row.split(", longest")[0], row.replace("60", "59"),
                    row.replace("repeats 29", "repeats 28"), row.replace("29", "0"), row.replace("29", "-1")]:
            with self.assertRaises(ValueError):
                source_pictures(summary + bad, result, platform="Linux")
        with self.assertRaises(ValueError):
            source_pictures((summary + row).replace("29", "30"), result, platform="Linux")
