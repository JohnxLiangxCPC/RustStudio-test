import unittest

from fixture_read_labels import capture, compare, parse


def log(*rows):
    return (f"system pre-gain labels: {len(rows)} runs, 0 frames omitted\n"
            + "\n".join(f"system pre-gain run: {count} {value}" for count, value in rows))


def trace(start=0, overlap=0):
    return dict(rows=[dict(packet=1, start=start, frames=128, mix_overlap=overlap)], omitted=0)


class Reads(unittest.TestCase):
    def test_shared_position_and_sequential_source(self):
        take = dict(source_blocks=dict(mix=[], runs=[[128, 3, 0]]),
                    input_sizes=dict(system=dict(packets=3)), capture=dict(system=0),
                    rejections=dict(system=trace()))
        data = capture(log((128, 0), (2879872, 256)), take)
        row, = data["refused"]
        self.assertEqual(data["adjacent"], dict(events=[dict(position=128, step=128)],
                                               distinct=128, coverage=dict(refused=128)))
        self.assertEqual(row["aligned_prior"], 128)
        self.assertEqual(row["aligned"], 0)
        self.assertEqual(row["around"], ["outside", 0, 127, 256])
        self.assertEqual(row["in_mix"], dict(distinct=0, occurrences=0))
        self.assertEqual(row["in_accepted"], dict(distinct=0, occurrences=0))

    def test_repeat_skip_after_a_confirmed_hole_at_both_widths(self):
        from fixture_read_labels import repeat_skips
        for period in (128, 256):
            ratio = period//128
            start = 101864
            first = 127104
            refusal = trace(start)
            refusal["rows"][0]["frames"] = period
            pair = dict(packet=1, prior=dict(positions=period, missing=period),
                        repeat=dict(positions=period, missing=0))
            take = dict(source_blocks=dict(mix=[dict(start=start-period, end=start,
                                                    before=first-period-1, after=first-period)],
                                          runs=[[period, 3*ratio, first-period]]),
                        input_sizes=dict(system=dict(packets=3)), capture=dict(system=period),
                        repeat_mix=dict(system=[pair]), rejections=dict(system=refusal))
            text = log((start-period, first-start), (period, "missing"), (period, first-period),
                       (2880000-start-period, first+period))
            reads = capture(text, take, period=period)
            self.assertEqual(reads["repeat_skips"], dict(states=dict(verified=1), packets=[1], distinct=period))
            self.assertEqual(reads["adjacent"]["events"], [dict(position=start+period, step=period)])
            self.assertNotIn("order_trial", reads)
            row = dict(packet=1, frames=period, intact=True, returned=dict(different=period))
            snapshots = dict(rows=[row], omitted=0)
            refusal["repeated_returns"] = dict(snapshots=snapshots)

            def trial():
                return capture(text, take, period=period)["order_trial"]

            self.assertEqual(trial(), dict(states=dict(continuous=1), packets=[1]))
            row["intact"] = False
            self.assertEqual(trial()["states"], dict(unavailable=1))
            row["intact"] = True
            row["returned"]["different"] -= 1
            self.assertEqual(trial()["states"], dict(not_all_different=1))
            row["returned"]["different"] = period
            snapshots["omitted"] = 1
            with self.assertRaisesRegex(ValueError, "truncated"):
                trial()
            snapshots["omitted"] = 0
            row["packet"] += 1
            with self.assertRaisesRegex(ValueError, "match"):
                trial()
            row["packet"] -= 1
            gap = take["source_blocks"]["mix"][0]
            for value, state in ((first-start-1, "discontinuous"), ("zero", "unknown_edge")):
                gap["before"] = value+start-period-1 if type(value) is int else None
                text = log((start-period, value), (period, "missing"), (period, first-period),
                           (2880000-start-period, first+period))
                self.assertEqual(trial(), dict(states={state: 1}, packets=[]))
            with self.assertRaises(ValueError):
                repeat_skips(reads, [pair, pair], period)
            reads["adjacent"]["coverage"]["refused"] = period-1
            with self.assertRaisesRegex(ValueError, "distinct"):
                repeat_skips(reads, [pair], period)
            reads["adjacent"]["events"].clear()
            with self.assertRaisesRegex(ValueError, "adjacent"):
                repeat_skips(reads, [pair], period)

    def test_repeat_skip_needs_original_labels_and_unique_content(self):
        from fixture_read_labels import repeat_skips
        pair = dict(packet=1, prior=dict(positions=128, missing=128), repeat=dict(positions=128, missing=0))
        for blocks, result in (([0, "unknown", 256], "unlabelled"), ([0, 0, 256], "other_sequence"),
                               ([0, 128, 256, 128], "seen_elsewhere"), ([0, 128, 256], "other_read")):
            runs = [(0, 128, 0), (128, 256, "zero")]
            reads = dict(refused=compare(runs, blocks, trace()), adjacent=dict(events=[], coverage={}))
            data = repeat_skips(reads, [pair], 128)
            self.assertEqual(data, dict(states={result: 1}, packets=[], distinct=0))

    def test_no_inference_across_unreadable_runs(self):
        from fixture_read_labels import adjacent_jumps
        for kind in ("zero", "missing", "unknown"):
            runs = [(0, 1, 23), (1, 2, kind), (2, 4, 400)]
            self.assertEqual(adjacent_jumps(runs, [], set(), 128), dict(events=[], distinct=0, coverage={}))

    def test_overlapping_jumps_count_each_label_once_and_use_mixed_evidence_first(self):
        from fixture_read_labels import adjacent_jumps
        # Jump over [128, 768) twice. A later read contains [128, 256).
        runs = [(0, 128, 0), (128, 256, 768), (256, 384, 0), (384, 512, 768), (512, 640, 128)]
        blocks = [0, 128, 256, 384, 384, 512]
        jumps = adjacent_jumps(runs, blocks, {1}, 256)
        self.assertEqual([r["step"] for r in jumps["events"]], [640, -896, 640, -768])
        self.assertEqual(jumps["distinct"], 640)
        self.assertEqual(jumps["coverage"], dict(mixed=128, accepted=256, refused=128, unseen=128))

    def test_both_halves_of_one_refused_delivery_are_excluded(self):
        take = dict(source_blocks=dict(mix=[], runs=[[256, 2, 0], [256, 1, 256],
                                                     [256, 1, 500], [256, 2, 628]]),
                    input_sizes=dict(system=dict(packets=3)), capture=dict(system=0),
                    rejections=dict(system=trace()))
        take["rejections"]["system"]["rows"][0]["frames"] = 256
        text = log((256, 0), (2879744, 628))
        event, = capture(text, take, period=256)["refused"]
        left, right = event["halves"]
        self.assertEqual(event["packet"], 1)
        self.assertEqual([left["start"], right["start"]], [0, 128])
        self.assertEqual(left["raw"], [0, 256, 628])
        self.assertEqual(right["raw"], [128, 500, 756])
        for half in (left, right):
            self.assertEqual(half["aligned_prior"], 128)
            self.assertEqual(half["in_mix"]["distinct"], 0)
            self.assertEqual(half["in_accepted"]["distinct"], 0)
        with self.assertRaises(ValueError):
            capture(text, take)
        take["source_blocks"]["runs"].pop()
        with self.assertRaises(ValueError):
            capture(text, take, period=256)

    def test_partial_labels_and_missing_positions_on_a_wide_rejection(self):
        data = trace(-16, 40)
        data["rows"][0]["frames"] = 256
        runs = [(0, 100, "zero"), (100, 140, "missing"), (140, 240, 156)]
        blocks = [0, 128, "unknown", 128]
        item, = compare(runs, blocks, data, width=256)
        left, right = item["halves"]
        self.assertEqual(left["positions"], dict(outside=16, zero=100, missing=12))
        self.assertIsNone(left["in_mix"])
        self.assertEqual(right["aligned"], 100)
        self.assertEqual(right["in_accepted"]["distinct"], 128)
        for bad in (blocks[:-1], blocks[:2]):
            with self.assertRaises(ValueError):
                compare(runs, bad, data, width=256)
        with self.assertRaises(ValueError):
            compare(runs, blocks, data)
        data["rows"][0]["mix_overlap"] = 12
        with self.assertRaises(ValueError):
            compare(runs, blocks, data, width=256)

    def test_labels_recur_later_and_in_accepted_packets(self):
        runs = parse(log((128, 0), (64, 192), (128, 128)), 320, [])
        row, = compare(runs, [0, 128, 192], trace())
        self.assertEqual(row["in_mix"], dict(distinct=128, occurrences=192))
        self.assertEqual(row["in_accepted"], dict(distinct=64, occurrences=64))
        self.assertEqual(row["aligned"], 0)

    def test_clipped_unknown_and_zero_differ_from_missing(self):
        gaps = [dict(start=32, end=48, before=None, after=200)]
        runs = parse(log((10, "unknown"), (22, "zero"), (16, "missing"), (20, 200)), 68, gaps)
        row, = compare(runs, [0, "unknown"], trace(-8, 16))
        self.assertIsNone(row["aligned"])
        self.assertIsNone(row["in_mix"])
        self.assertEqual(row["positions"], dict(unknown=10, zero=22, missing=16, labelled=20, outside=60))
        with self.assertRaises(ValueError):
            compare(runs, [0, "unknown"], trace(-8, 15))

    def test_reject_truncation_wrong_total_and_nonmaximal_runs(self):
        for text in (log((128, 0)).replace("0 frames", "1 frames"), log((127, 0)), log((128, 4799900)),
                     log((64, 0), (64, 64)), log((128, "missing")), log((128, "other"))):
            with self.assertRaises(ValueError):
                parse(text, 128, [])
        with self.assertRaises(ValueError):
            compare([(0, 128, 0)], [0, 128], dict(trace(), omitted=1))

    def test_repeated_labels_and_gap_boundaries(self):
        text = log((4, 20), (4, 20), (2, "missing"), (5, 31))
        gap = dict(start=8, end=10, before=23, after=31)
        self.assertEqual(len(parse(text, 15, [gap])), 4)
        for changed in (dict(gap, start=7), dict(gap, before=24), dict(gap, after=None)):
            with self.assertRaises(ValueError):
                parse(text, 15, [changed])
