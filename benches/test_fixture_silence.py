import unittest

from fixture_silence import capture, check
from test_fixture_native import sample

TEXT = """system zero packets: 1 retained, 0 omitted
system zero packet: 0 starts 1128 for 128 frames, channels 3, clock accepted
system zero cycles: 0 packet 21 cycle 512, previous 256 offset 128, next 640 offset 0
system zero read: packet 21 pre-gain zeros neither 2, left 4, right 2, both 120, missing 0, unchecked 0
system stereo zero run after gap 0 began at packet 21. Retained frames 128 (accepted packet count 1). Before gain at those positions, 120 frames were zero on both channels, 8 had signal, 0 were missing and 0 were unchecked."""


def trial():
    t = sample()
    t["source_blocks"]["runs"][1:2] = [[128, 1, "zero"], [128, 74, 23*128]]
    for name in ("system", "microphone"):
        track = t["packets"][name]
        track["losses"] = [dict(start=r["start"], frames=128) for r in track["mix_returns"]]
    return t


class StereoReturnChecks(unittest.TestCase):
    def test_reconstructed_summary_and_mic_without_labels(self):
        t = trial()
        data = capture(TEXT+"\n"+TEXT.replace("system", "microphone"), t, t["packets"])
        self.assertEqual(data["system"], data["microphone"])
        row, = data["system"]["returns"]
        self.assertEqual(row["read"]["both"], 120)
        self.assertEqual(row["empty"], "positioned")

    def test_incomplete_history_has_no_implicit_counts(self):
        t = trial()
        out = check(TEXT.replace("0 omitted", "7 omitted"), t, t["packets"], "system")
        self.assertEqual(out, dict(complete=False))
        t["input_sizes"]["system"]["max_frames"] = 256
        self.assertIsNone(capture(TEXT, t, t["packets"]))

    def test_silent_rejection_has_no_mixer_run(self):
        t = trial()
        t["rejections"]["system"]["rows"] = [dict(packet=21)]
        text = TEXT.split("system zero read")[0].replace("clock accepted", "clock rejected")
        out = check(text, t, t["packets"], "system")
        self.assertEqual(out, dict(complete=True, raw_stereo=1, rejected_stereo=1, returns=[], other_runs=[]))

    def test_nonreturn_zero_run_crossing_first_read(self):
        t = trial()
        text = TEXT.split("system stereo")[0].replace("packet 21", "packet 20")
        text = text.replace("1128", "-96").replace("offset 128", "offset 0")
        text = text.replace("both 120", "both 24").replace("unchecked 0", "unchecked 96")
        t["source_blocks"]["runs"][:3] = [[128, 20, 0], [128, 1, "zero"], [128, 75, 22*128]]
        data = check(text, t, t["packets"], "system")
        self.assertFalse(data["returns"])
        row, = data["other_runs"]
        self.assertEqual(row["positions"], dict(start=-96, frames=128, before=96, within=32, after=0,
                                                missing=dict(system=0, microphone=0)))
        self.assertEqual(row["read"]["both"], 24)

    def test_mic_loss_within_a_short_visible_suffix(self):
        from fixture_silence import positions
        tracks = dict(system=dict(mix_returns=[]),
                      microphone=dict(mix_returns=[dict(start=2879970, end=2880000)]))
        clipped = positions(dict(start=2879920, count=2), tracks)
        self.assertEqual([clipped[k] for k in ("before", "within", "after")], [0, 80, 176])
        self.assertEqual(clipped["missing"], dict(system=0, microphone=30))
        for first in (-129, 2880000):
            outside = positions(dict(start=first, count=1), tracks)
            self.assertEqual(outside["within"], 0)
            self.assertEqual(outside["missing"]["microphone"], 0)

    def test_moved_or_misreported_reading(self):
        t = trial()
        for old, new in (("clock accepted", "clock rejected"), ("offset 128", "offset 127"),
                         ("starts 1128", "starts 1129"), ("channels 3", "channels 2"),
                         ("both 120", "both 119"), ("8 had signal", "0 had signal"),
                         ("gap 0", "gap 1"), ("were missing", "are missing")):
            with self.subTest(field=old), self.assertRaises(ValueError):
                check(TEXT.replace(old, new), t, t["packets"], "system")
