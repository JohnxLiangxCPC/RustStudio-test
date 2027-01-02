"""Single-channel evidence is never promoted to a complete stereo label."""
from copy import deepcopy
from unittest import TestCase

from numbered_channels import classify, summarize
from numbered_returns import parse


TEXT = """system numbered packets: 2 of 5 verified, 0 retained, 0 omitted
system label runs: 2 retained, 0 packets omitted
system label run: 1 0 1
system label run: 3 256 1
system gap trace: 0 intervals, 0 omitted
system channel failures: 3 retained, 0 omitted
system channel failure: 0 128 0 0 - 128 0 0 - 0 0
system channel failure: 2 0 0 0 128 0 0 0 256 128 128
system channel failure: 4 0 0 0 384 128 0 0 - 0 0"""
SIZES = dict(packets=5, min_frames=128, max_frames=128)


class ChannelFailures(TestCase):
    def test_all_failures_and_earlier_report(self):
        old = TEXT.split("system channel failures")[0]
        self.assertNotIn("channels", parse(old, SIZES))
        data = parse(TEXT, SIZES)
        self.assertEqual(summarize(data, {2}), dict(leading=dict(both_zero=1), interior=dict(shifted=1),
                                                   trailing=dict(right_zero=1), rejected=dict(shifted=1)))
        self.assertEqual(data["verified"], 2)
        self.assertEqual(data["channels"][1]["right"]["first"], 256)

    def test_bounded_channel_history_matches_every_unverified_packet(self):
        def read(count):
            rows = [f"system numbered packets: 1 of {count+1} verified, 0 retained, 0 omitted",
                    "system label runs: 1 retained, 0 packets omitted", "system label run: 0 0 1",
                    "system gap trace: 0 intervals, 0 omitted",
                    f"system channel failures: {count} retained, 0 omitted"]
            rows.extend(f"system channel failure: {i} 128 0 0 - 128 0 0 - 0 0" for i in range(1, count+1))
            return parse("\n".join(rows), dict(SIZES, packets=count+1))

        for count in (256, 257, 512):
            data = read(count)
            self.assertEqual(summarize(data, set())["trailing"], {"both_zero": count})
        with self.assertRaisesRegex(ValueError, "truncated channel"):
            read(513)
        data["packets"] += 1
        data["channels"].append(dict(data["channels"][-1], packet=513))
        with self.assertRaisesRegex(ValueError, "invalid channel list"):
            summarize(data, set())

    def test_expected_classes_preserve_unknowns(self):
        for side, paired, reason in (("128 0 0 -", 0, "left_zero"), ("64 0 0 -", 64, "partial_zero"),
                                     ("0 3 0 -", 125, "invalid"), ("0 0 2 -", 128, "discontinuous")):
            data = parse(TEXT.replace("0 0 0 128 0 0 0 256 128 128", f"{side} 0 0 0 256 {paired} {paired}"), SIZES)
            self.assertEqual(classify(data["channels"][1]), reason)

    def test_incomplete_or_inconsistent_history_fails(self):
        for a, b in (("0 omitted\nsystem channel failure: 0", "1 omitted\nsystem channel failure: 0"),
                     ("3 retained", "4 retained"), ("failure: 2", "failure: 1"),
                     ("0 0 0 256", "0 0 0 128"), ("0 0 0 128", "0 0 0 4799873"),
                     ("256 128 128", "256 128 127"), ("128 0 0 -", "128 1 0 -"),
                     ("128 0 0 -", "128 0 0 1"), ("128 0 0 -", "128 0 1 -")):
            with self.subTest(a=a, b=b), self.assertRaises(ValueError):
                parse(TEXT.replace(a, b), SIZES)
        data = parse(TEXT, SIZES)
        for key, value in (("packet", True), ("paired", 127), ("disagree", 129)):
            bad = deepcopy(data)
            bad["channels"][1][key] = value
            with self.assertRaises(ValueError):
                summarize(bad, set())
