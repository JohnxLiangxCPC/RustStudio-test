import math
import unittest

from compact_audio import compare, retained
from numbered_aac import LEAD_IN, RATE

TEXT = """system stereo zero run after gap 0 began at packet 7. Retained frames 128 (accepted packet count 1). Before gain at those positions, 128 frames were zero on both channels, 0 had signal, 0 were missing and 0 were unchecked.
system zero read: packet 7 pre-gain zeros neither 0, left 0, right 0, both 128, missing 0, unchecked 0"""


def track():
    return dict(zero_returns={7: dict(empty="sized", following="verified", count=1)},
                gaps=[dict(packet_index=7, start=384, frames=128)], rejected=set(), mix_returns=[])


def check(system, text=TEXT, *, cut=False, mic=(), windows=None):
    def sample(i, gain):
        tone = 0 if 512 <= i < 640 else .3
        return gain*math.cos(math.tau*440*i/RATE)+tone*math.sin(math.tau*660*i/RATE)
    pcm = [sample(i-LEAD_IN, g) for i in range(3072) for g in (.1, .4)]
    files = [dict(audio_packets=n) for n in ([2, 1] if cut else [3])]
    tracks = dict(system=system, microphone=dict(mix_returns=mic))
    return compare(text, tracks, files, 1024, pcm, zero_windows=windows)["sized"]


class CompactAudio(unittest.TestCase):
    def test_report_keeps_both_channels_and_excludes_decoder_restarts(self):
        result = check(track())
        self.assertEqual(result["status"], {"compared": 1})
        self.assertEqual(result["pre_gain"]["both"], 128)
        for side, gain in (("left", .1), ("right", .4)):
            levels = result["levels"]
            self.assertAlmostEqual(levels["system_during_"+side][1], 0, places=10)
            self.assertAlmostEqual(levels["system_after_"+side][0], .3, places=10)
            self.assertAlmostEqual(levels["microphone_during_"+side][0], gain, places=10)
        self.assertEqual(check(track(), cut=True)["status"], {"restart": 1})
        self.assertEqual(check(track(), mic=[dict(start=639, end=640)])["status"], {"other_loss": 1})
        system = track()
        system["zero_returns"][7]["following"] = "gap"
        self.assertEqual(check(system)["status"], {"no_single_pair": 1})

    def test_match_profiling_and_audio_without_exposing_packet_timestamps(self):
        row = dict(gap=0, packets=1, empty="sized", successor="verified", gap_frames=128)
        for key, wrong in (("gap", 1), ("packets", 2), ("empty", "none"), ("successor", "gap"),
                           ("gap_frames", 256)):
            with self.assertRaisesRegex(ValueError, "another gap"):
                check(track(), windows=[dict(row, **{key: wrong})])
        for bad in ([], [row, row]):
            with self.assertRaisesRegex(ValueError, "inventory"):
                check(track(), windows=bad)
        self.assertNotIn("audio", row)
        result = check(track(), windows=[row])
        audio = row["audio"]
        self.assertEqual(set(audio), {"status", "pre_gain", "levels"})
        self.assertEqual(audio["pre_gain"]["both"], 128)
        self.assertEqual(audio["status"], "compared")
        self.assertEqual(audio["levels"], {key: ends[0] for key, ends in result["levels"].items()})
        check(track(), cut=True, windows=[row])
        self.assertEqual(row["audio"]["status"], "restart")
        self.assertNotIn("levels", row["audio"])

    def test_require_correct_delivery_acceptance_and_mixer_intersection(self):
        for bad in ("", TEXT+TEXT, TEXT.replace("gap 0", "gap 1"), TEXT.replace("both 128", "both 127"),
                    TEXT.replace("packet 7.", "packet 8."), TEXT.replace("128 frames were", "127 frames were")):
            with self.assertRaises(ValueError):
                retained(bad, track())
        system = track()
        system["rejected"].add(7)
        with self.assertRaises(ValueError):
            retained(TEXT, system)
        system = track()
        system["mix_returns"] = [dict(start=522, end=532)]
        with self.assertRaises(ValueError):
            check(system)
        mixed = TEXT.replace("128 frames were", "118 frames were").replace("0 were missing", "10 were missing")
        mixed = mixed.replace("both 128, missing 0", "both 118, missing 10")
        self.assertEqual(check(system, mixed)["status"], {"missing": 1})

    def test_omitted_reads_do_not_become_received_silence(self):
        system = track()
        system["zero_returns"][80] = system["zero_returns"].pop(7)
        system["gaps"][0]["packet_index"] = 80
        lines = "\n".join(f"system zero read: packet {i} pre-gain zeros neither 0, left 128, "
                          "right 0, both 0, missing 0, unchecked 0" for i in range(64))
        row = dict(gap=0, packets=1, empty="sized", successor="verified", gap_frames=128)
        result = check(system, lines, windows=[row])
        self.assertEqual(row["audio"], {"status": "untraced", "pre_gain": None})
        self.assertEqual(result["status"], {"untraced": 1})
        self.assertFalse(result["levels"])
        self.assertFalse(result["pre_gain"])
