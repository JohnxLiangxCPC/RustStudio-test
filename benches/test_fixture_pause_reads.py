from unittest import TestCase

from fixture_read_labels import capture, parse, pause_reads
from fixture_recovery import STABLE
from test_fixture_read_labels import log, trace


def hold(start=10, end=20):
    return dict(mix_interval=[start, end], confirmed_ticks=end-start)


class PausedReads(TestCase):
    def test_crossing_pause_and_rejection(self):
        take = dict(source_blocks=dict(mix=[], runs=[[128, 3, 0]]),
                    input_sizes=dict(system=dict(packets=3)), capture=dict(system=0),
                    rejections=dict(system=trace()), audio_server_pause=hold())
        r = capture(log((128, 0), (2879872, 256)), take)
        data = r["pause"]
        self.assertEqual(data["during"], dict(labelled=10))
        self.assertEqual(data["after"], dict(labelled=48000))
        self.assertEqual((data["first"], data["stable"], data["source"]), (0, 108, 256))
        self.assertEqual(data["refused"], [dict(packet=1, offset=-20, overlap=10)])
        self.assertEqual(r["refused"][0]["in_mix"]["distinct"], 0)

    def test_distinguish_gap_zero_unknown_and_exact_progression(self):
        text = log((15, 0), (8, "missing"), (10, "zero"), (3, "unknown"), (STABLE, 1000))
        gaps = [dict(start=15, end=23, before=14, after=None)]
        data = pause_reads(parse(text, 36+STABLE, gaps), hold(), [])
        self.assertEqual(data["during"], dict(labelled=5, missing=5))
        self.assertEqual(data["after"], dict(missing=3, zero=10, unknown=3, labelled=STABLE))
        self.assertEqual((data["first"], data["stable"]), (16, 16))

    def test_same_labels_across_stop_and_half_open_edges(self):
        runs = [(0, 3000, 0)]
        data = pause_reads(runs, hold(128, 256), [dict(packet=i, start=i*128) for i in range(3)])
        self.assertEqual([r["overlap"] for r in data["refused"]], [0, 128, 0])
        self.assertEqual((data["first"], data["stable"], data["source"]), (0, 0, 256))

    def test_confirmation_must_fit_first_second(self):
        runs = [(0, 48021-STABLE, "zero"), (48021-STABLE, 48100, 700)]
        data = pause_reads(runs, hold(), [])
        self.assertEqual(data["first"], 48001-STABLE)
        self.assertIsNone(data["stable"])
        self.assertIsNone(data["source"])
        self.assertIsNone(pause_reads([(0, 48020, "unknown")], hold(), [])["first"])

    def test_missing_stop_bounds_or_incomplete_reads(self):
        for interval in [hold(1, 1), hold(-1, 2), hold(10, 100), dict(hold(), confirmed_ticks=5)]:
            with self.assertRaises(ValueError):
                pause_reads([(0, 50, 0)], interval, [])
        with self.assertRaises(ValueError):
            pause_reads([(0, 10, 0), (12, 30, 100)], hold(), [])
