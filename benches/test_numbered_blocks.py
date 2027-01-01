"""Changing packet widths, partial stereo labels and independent source clocks."""
import unittest

from numbered_blocks import compare, match_mix, unpack


class LabelledBlocks(unittest.TestCase):
    sizes = dict(packets=4, raw=768, min_frames=128, max_frames=256, size_changes=2)
    text = """system labelled blocks: 4 packets, 0 unsupported, 4 runs, 0 blocks omitted
system labelled block: 256 2 0
system labelled block: 128 2 256
system labelled block: 256 1 512
system labelled block: 256 1 768
system size changes: 2 retained, 0 omitted
system size change: packet 1 starts 256, 256 to 128 frames, offset 0, cycle 256, wait unknown
system size clock: packet 1 continuous, marked false, corrected offset 0
system size change: packet 3 starts 640, 128 to 256 frames, offset 128, cycle 640, wait 0 ns
system size clock: packet 3 reset, marked false, corrected offset 128
system gap trace: 1 intervals, 0 omitted
system gap cycles: 384 to 640, missing 128 input frames
system gap native: 0 packet 3 driver 256, available 1 to 1"""
    track = dict(gaps=[dict(prior_frames=128, frames=128, wait_ns=0, xrun_delta=None)],
                 mix_returns=[dict(gap=0, end=640)])
    decisions = dict(omitted=0, rows=[], gap_packets=[dict(packet=3, returning=dict(accepted=True, late_frames=0))])

    def test_raw_jump_does_not_imply_skipped_source_frames(self):
        result = compare(self.text, self.sizes, self.track, self.decisions)
        join, leave = result["edges"]
        self.assertEqual(join["source_skip"], 0)
        self.assertEqual(leave["prior"], [384])
        self.assertEqual(leave["current"], [512, 768])
        self.assertEqual((leave["offset"], leave["source_skip"], leave["inside_skip"]), (128, 0, 128))
        self.assertEqual(leave["mix_ends"], [640])
        self.assertIsNone(leave["xrun_delta"])
        self.assertEqual(result["totals"], dict(labelled=6, zero=0, unknown=0, skips=1, reversals=0))

    def test_unlabelled_half_does_not_bridge_or_poison_its_neighbor(self):
        for value in ("zero", "unknown"):
            result = compare(self.text.replace("1 512", "1 "+value), self.sizes, self.track, self.decisions)
            end = result["edges"][-1]
            self.assertEqual(end["current"], [value, 768])
            self.assertIsNone(end["source_skip"])
            self.assertIsNone(end["inside_skip"])
            self.assertEqual(result["totals"][value], 1)
            self.assertEqual(result["totals"]["skips"], 0)

    def test_reversal_and_rejection_are_independent(self):
        text = self.text.replace("1 512", "1 384").replace("packet 3 reset", "packet 3 rejected")
        refused = dict(packet=3, returning=dict(accepted=False, late_frames=None))
        data = dict(omitted=0, rows=[dict(packet=3)], gap_packets=[refused])
        end = compare(text, self.sizes, self.track, data)["edges"][-1]
        self.assertFalse(end["accepted"])
        self.assertEqual(end["source_skip"], -128)
        with self.assertRaisesRegex(ValueError, "rejection trace"):
            compare(text, self.sizes, self.track, self.decisions)

    def test_constant_control_and_raw_size_checks(self):
        text = """system labelled blocks: 2 packets, 0 unsupported, 1 runs, 0 blocks omitted
system labelled block: 256 4 128
system size changes: 0 retained, 0 omitted"""
        sizes = dict(packets=2, raw=512, min_frames=256, max_frames=256, size_changes=0)
        self.assertEqual(unpack(text, sizes)[1], [[128, 256], [384, 512]])
        for old, new in (("0 unsupported", "1 unsupported"), ("0 blocks omitted", "1 blocks omitted"),
                         ("256 2 0", "256 1 0"), ("256 1 512", "128 1 512"),
                         ("1 768", "1 4799873"), ("128 2 256", "128 999999 256"),
                         ("packet 3 starts", "packet 2 starts"), ("offset 128, cycle", "offset 0, cycle"),
                         ("0 omitted", "1 omitted"), ("packet 3 driver", "packet 2 driver")):
            with self.subTest(old=old), self.assertRaises(ValueError):
                compare(self.text.replace(old, new), self.sizes, self.track, self.decisions)


class LabelledMix(unittest.TestCase):
    text = """system labelled mix: 960 frames, 2 gaps, incomplete false
system labelled loss: 12 16 11 12
system labelled loss: 512 640 511 640"""
    track = dict(mix_returns=[dict(start=12, end=16), dict(start=512, end=640, gap=0)])
    blocks = dict(edges=[dict(gap=0, packet=3, prior=[384], current=[512, 768], mix_ends=[640])])

    def test_relative_to_the_last_prior_and_first_returning_frame(self):
        first, second = match_mix(self.text, self.blocks, self.track, 960)
        self.assertEqual(first["source_skip"], 0)
        self.assertNotIn("packet", first)
        self.assertEqual(second["packet"], 3)
        self.assertEqual((second["source_skip"], second["before_delta"], second["after_delta"]), (128, 0, 128))
        reverse = match_mix(self.text.replace("511 640", "511 384"), self.blocks, self.track, 960)[1]
        self.assertEqual((reverse["source_skip"], reverse["after_delta"]), (-128, -128))

    def test_invalid_and_unknown_boundaries(self):
        for old, new in (("false", "true"), ("2 gaps", "1 gaps"), ("960", "961"), ("512", "513"),
                         ("640 511", "641 511"), ("511", "4800000"), ("511", "unknown")):
            with self.subTest(old=old), self.assertRaises(ValueError):
                match_mix(self.text.replace(old, new), self.blocks, self.track, 960)
        with self.assertRaises(ValueError):
            match_mix(self.text, {"edges": []}, self.track, 960)
        mixed = match_mix(self.text.replace("511 640", "- 640"), self.blocks, self.track, 960)[1]
        self.assertIsNone(mixed["source_skip"])
        self.assertIsNone(mixed["before_delta"])
        self.assertEqual(mixed["after_delta"], 128)
        edge = dict(self.blocks["edges"][0], prior=[256, "unknown"], current=["zero"])
        raw = match_mix(self.text, dict(edges=[edge]), self.track, 960)[1]
        self.assertEqual(raw["source_skip"], 128)
        self.assertIsNone(raw["before_delta"])
        self.assertIsNone(raw["after_delta"])

    def test_recording_edges_and_complete_control(self):
        text = self.text.replace("12 16 11 12", "0 16 - 12").replace("512 640 511 640", "512 960 511 -")
        track = dict(mix_returns=[dict(start=0, end=16), dict(start=512, end=960)])
        self.assertEqual([x["source_skip"] for x in match_mix(text, self.blocks, track, 960)], [None, None])
        for old, new in (("- 12", "0 12"), ("511 -", "511 512")):
            with self.assertRaises(ValueError):
                match_mix(text.replace(old, new), self.blocks, track, 960)
        control = "system labelled mix: 960 frames, 0 gaps, incomplete false"
        self.assertEqual(match_mix(control, dict(edges=[]), dict(mix_returns=[]), 960), [])
