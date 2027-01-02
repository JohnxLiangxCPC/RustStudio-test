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
        self.assertEqual(row["aligned_prior"], 128)
        self.assertEqual(row["aligned"], 0)
        self.assertEqual(row["around"], ["outside", 0, 127, 256])
        self.assertEqual(row["in_mix"], dict(distinct=0, occurrences=0))
        self.assertEqual(row["in_accepted"], dict(distinct=0, occurrences=0))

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
