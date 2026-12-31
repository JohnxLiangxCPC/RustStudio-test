"""Check independent packet restarts, edit windows and the opt-in guard."""
from array import array
from io import BytesIO
import unittest

from saved_aac_history import restart, verify_edits
from saved_player import run


AAC = bytes.fromhex("ff f1 4c 80 01 1f fc 01")
REFERENCE = array("f", [0.]) * (6*2048)


def stream():
    return BytesIO(AAC*6)


def report(frames):
    return (f"Linux AAC edits: {48000+frames} stereo frames at 48000 Hz including lead-in. "
            f"Last file 00002.mp4 presents {frames} frames. For a full AAC decode without edits, "
            f"keep frames 2944..{2944+frames} (zero-based, end excluded). "
            "Use a player that supports MP4 edit lists.")


def take(frames):
    edits = [dict(frames=n, leading=k, peak=.0001, seeks=4) for n, k in ((48000, 0), (frames, 2944))]
    return dict(decoded=dict(edits=edits))


class History(unittest.TestCase):
    def test_restart_preserves_sample_clock_and_excludes_padding(self):
        reads = []

        def decode(source, offsets, start, end):
            self.assertEqual(offsets, list(range(0, 49, 8)))
            reads.append((start, end))
            pcm = REFERENCE[start*2048:end*2048]
            if start:
                pcm[0] = .25
                pcm[-1] = .75
            return pcm

        fresh, cuts = restart(stream(), [3, 2, 1], 4400, REFERENCE, decode)
        self.assertEqual(reads, [(0, 6), (3, 5), (5, 6)])
        self.assertEqual(len(fresh), len(REFERENCE))
        self.assertEqual([(x["start"], x["frames"], x["first_peak"]) for x in cuts],
                         [(1472, 2048, .25), (3520, 880, .25)])

    def test_reference_and_packet_count(self):
        with self.assertRaisesRegex(ValueError, "reference changed"):
            restart(stream(), [3, 3], 4400, REFERENCE, lambda *_: REFERENCE[:-1])
        with self.assertRaisesRegex(ValueError, "trailing"):
            restart(stream(), [3, 2], 4400, REFERENCE, None)
        with self.assertRaisesRegex(ValueError, "incomplete restarted"):
            restart(stream(), [3, 3], 4400, REFERENCE, lambda *_: REFERENCE)

    def test_saved_report_per_take(self):
        takes = [take(6400), take(8000)]
        lines = [report(6400), report(8000)]
        verify_edits("\n".join(lines), takes)
        self.assertEqual(takes[1]["presentation"]["last_window"], [2944, 10944])
        for invalid in (lines[:1], lines[::-1], lines*2, [lines[0], lines[1].replace("10944", "10945")]):
            with self.assertRaises(ValueError):
                verify_edits("\n".join(invalid), takes)

    def test_opt_in_requires_full_hd(self):
        for value in (1, True, "yes"):
            with self.assertRaisesRegex(ValueError, "history"):
                run(None, None, 4, aac_edits=value)
