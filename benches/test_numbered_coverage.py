"""Whole-recording coverage of rejected labels, including incomplete stereo."""
from unittest import TestCase

from numbered_coverage import coverage, expand, parse_runs
from numbered_return_report import compare
from numbered_returns import parse
from test_numbered_return_report import example


class LabelRuns(TestCase):
    def test_high_pressure_runs_are_bounded_and_must_be_complete(self):
        def parse_count(n, omitted=0):
            rows = [f"system label runs: {n} retained, {omitted} packets omitted"]
            rows.extend(f"system label run: {i} 0 1" for i in range(n))
            return parse_runs("\n".join(rows), dict(packets=n, verified=n))
        for count in (256, 257, 512, 513, 4096):
            self.assertEqual(len(parse_count(count)), count)
        for args in ((4097, 0), (4096, 1), (512, 1), (256, 1)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                parse_count(*args)

    def test_round_trip_duplicate_and_nonadjacent_partial_overlap(self):
        text = ("system numbered packets: 6 of 6 verified, 1 retained, 0 omitted\n"
                "system numbered repeat: 2 0 128 256 384\n"
                "system label runs: 2 retained, 0 packets omitted\n"
                "system label run: 0 0 5\nsystem label run: 5 288 1")
        text += ("\nsystem gap trace: 1 intervals, 0 omitted\n"
                 "system gap cycles: 2000 to 2256, missing 128 input frames\n"
                 "system gap native: 0 packet 1 driver 256, available 1 to 1")
        data = parse(text, dict(packets=6, min_frames=128, max_frames=128))
        self.assertEqual(data["gap_packets"], [1])
        for first, missing in [(288, 32), (256, 0), (640, 128)]:
            data["runs"][1][1] = first
            result = coverage(data, {2})
            self.assertEqual(result["distinct_rejected"], 128)
            self.assertEqual(result["rejected_absent_from_accepted"], [missing]*2)
            self.assertEqual(result["repeats"][0]["absent_from_accepted"], [missing]*2)
        with self.assertRaises(ValueError):
            parse_runs(text.replace("0 packets omitted", "1 packets omitted"), data)

    def test_skip_uses_all_accepted_positions_and_bounds_unknowns(self):
        data = dict(packets=5, verified=4, runs=[[0, 0, 1], [1, 512, 1], [2, 192, 2]], events=[])
        for rejected, expected in [(set(), [0, 128]), ({3}, [128, 256]), ({4}, [128, 128])]:
            row = coverage(data, rejected, bound_skips=True)["boundaries"]["brackets"][0]
            self.assertEqual(row["absent_from_accepted"], expected)
        for rejected in [{0}, {1}]:
            row = coverage(data, rejected, bound_skips=True)["boundaries"]["brackets"][0]
            self.assertNotIn("absent_from_accepted", row)

    def test_rejected_union_and_unknowns(self):
        data = dict(packets=6, verified=4, runs=[[0, 0, 2], [2, 192, 1], [4, 512, 1]], events=[])
        result = coverage(data, {1, 2, 3})
        self.assertEqual(result["unknown_packets"], dict(accepted=1, rejected=1))
        self.assertEqual(result["distinct_rejected"], 192)
        self.assertEqual(result["rejected_absent_from_accepted"], [64, 192])
        self.assertEqual(result["distinct_accepted"], 256)

    def test_interior_excludes_unplayed_tail_and_outside_rejections(self):
        data = dict(packets=6, verified=6, runs=[[0, 0, 5], [5, 320, 1]], events=[])
        result = coverage(data, {0, 2, 4})
        self.assertEqual(result["interior"], dict(span=384, absent_from_accepted=[64, 64],
                                                 absent_from_all=[0, 0]))
        self.assertEqual(result["rejected_absent_from_accepted"], [320, 320])
        self.assertEqual(result["duplicate_accepted"], 64)
        self.assertIsNone(coverage(data, set(range(6)))["interior"])

    def test_unknowns_change_bounds_on_interior_holes(self):
        data = dict(packets=5, verified=3, runs=[[0, 0, 1], [2, 128, 1], [4, 640, 1]], events=[])
        result = coverage(data, {2, 3})
        self.assertEqual(result["interior"], dict(span=768, absent_from_accepted=[384, 512],
                                                 absent_from_all=[128, 384]))

    def test_only_equal_stereo_pairs_can_supply_missing_labels(self):
        def failed(i, zeros, diff):
            side = dict(first=None, zeros=zeros, invalid=0, jumps=0)
            return dict(packet=i, left=side, right=side, paired=128-zeros, disagree=diff)

        data = dict(packets=5, verified=3, runs=[[0, 0, 1], [2, 128, 1], [4, 640, 1]], events=[])
        self.assertNotIn("unverified_stereo_frames", coverage(data, {2, 3}))
        data["channels"] = [failed(1, 128, 0), failed(3, 16, 4)]
        result = coverage(data, {2, 3})
        self.assertEqual(result["unverified_stereo_frames"], dict(accepted=0, rejected=108))
        self.assertEqual(result["rejected_absent_from_accepted"], [128, 128])
        self.assertEqual(result["interior"], dict(span=768, absent_from_accepted=[512, 512],
                                                 absent_from_all=[276, 384]))
        data["channels"][0] = failed(1, 32, 15)
        result = coverage(data, {2, 3})
        self.assertEqual(result["rejected_absent_from_accepted"], [47, 128])
        self.assertEqual(result["interior"]["absent_from_accepted"], [431, 512])
        data["channels"][0]["disagree"] = 97
        with self.assertRaises(ValueError):
            coverage(data, {2, 3})
        data["channels"].pop(0)
        with self.assertRaises(ValueError):
            coverage(data, {2, 3})

    def test_brackets_separate_unknown_deliveries_from_missing_source_labels(self):
        data = dict(packets=11, verified=5, runs=[[1, 0, 2], [4, 256, 1], [5, 512, 1], [8, 0, 1]], events=[])
        result = coverage(data, {2, 3, 8})["boundaries"]
        self.assertEqual((result["leading_unknown"], result["trailing_unknown"]), (1, 2))
        self.assertEqual(result["brackets"], [
            dict(before=2, after=4, source_skip=0, unknown=1, rejected=[2, 3]),
            dict(before=4, after=5, source_skip=128, unknown=0, rejected=[]),
            dict(before=5, after=8, source_skip=-640, unknown=2, rejected=[8]),
        ])
        data.update(verified=1, runs=[[6, 0, 1]])
        self.assertEqual(coverage(data, set())["boundaries"],
                         dict(leading_unknown=6, trailing_unknown=4, brackets=[]))

    def test_conflicting_counts_and_ranges(self):
        for runs in ([], [[0, 1, 1]], [[1, 1, 2]], [[0, -1, 2]], [[0, 4_799_745, 2]],
                     [[0, 0, 1], [0, 128, 1]], [[0, 0, True], [1, 128, 1]]):
            with self.assertRaises(ValueError):
                expand(dict(packets=2, verified=2, runs=runs))

    def test_check_every_label_against_the_rejection_trace(self):
        take = example()
        self.assertNotIn("coverage", compare(take))
        data = take["numbered_returns"]
        data["runs"] = [[0, 2048, 1], [1, 0, 9]]
        self.assertEqual(compare(take)["coverage"]["rejected_absent_from_accepted"], [128, 128])
        data["events"][0]["labels"][2] = 512
        with self.assertRaises(ValueError):
            compare(take)

    def test_unknown_rejection_and_rejected_follower(self):
        data = dict(packets=4, verified=3, runs=[[0, 0, 2], [3, 256, 1]],
                    events=[dict(packet=2, labels=[0, 128, None, None])])
        self.assertIsNone(coverage(data, {2, 3})["repeats"][0]["absent_from_accepted"])
        with self.assertRaises(ValueError):
            coverage(data, {2})
