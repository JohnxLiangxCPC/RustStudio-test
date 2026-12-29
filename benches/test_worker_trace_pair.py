"""Validate the paired trial without a live daemon."""
import tempfile
import unittest

from worker_trace_pair import NODES, counters, edges, frame_count, match_edges, parse_audio, placement


def cycle(index, runs):
    return [{"type": "info", "count": index},
            {"type": "clock", "nsec": 10*index, "id": 8, "rate": "1/48000"},
            *[{"type": "follower", "name": name, "id": i, "xrun_count": value}
              for i, (name, value) in enumerate(zip(NODES, runs))]]


class WorkerTracePair(unittest.TestCase):
    def test_delta_inside_both_reads(self):
        data = cycle(0, (0, 0)) + cycle(1, (3, 1)) + cycle(2, (3, 3)) + cycle(3, (9, 9))
        self.assertEqual(counters(data, 9, 21),
                         dict(cycles=2, span_ns=10, system=0, microphone=2))

    def test_incomplete_counts_never_become_zero(self):
        a = cycle(1, (3, 2))
        b = cycle(2, (3, 3))
        for tail in [[], b[:-1], b + b[-1:], cycle(3, (3, 3)), cycle(2, (3, 1)),
                     b[:-1] + [dict(b[-1], id=7)]]:
            with self.assertRaises((ValueError, KeyError)):
                counters(a + tail, 0, 40)

    def test_libtest_prefix_and_separate_tracks(self):
        result = parse_audio("test example ... pair polls 86 peak_other_ns 76\n"
                             "pair system 80 120000 0 0 0 80\n"
                             "pair microphone 79 119488 1 512 0 79\nok")
        self.assertEqual(result["system"]["missing"], 0)
        self.assertEqual(result["microphone"]["missing"], 512)

    def test_match_only_same_input_inside_observed_cycles(self):
        data = cycle(1, (5, 3)) + cycle(2, (6, 3))
        data[1]["nsec"], data[5]["nsec"] = 10000000, 20000000
        events = {"system": [(480, 960, 512, 320), (960, 1400, 120, 500)],
                  "microphone": [(480, 960, 512, None)]}
        result = counters(data, 0, 30000000, events)["gaps"]
        self.assertEqual(result["system"], dict(rise=1, flat=0, unknown=1,
                                                frames_with_rise=512, peak_wait_ns=320))
        self.assertEqual(result["microphone"], dict(rise=0, flat=1, unknown=0,
                                                    frames_with_rise=0, peak_wait_ns=None))

    def test_repeated_rounded_clocks_and_resets_are_unknown(self):
        rows = [(stamp, i, 1, {NODES[0]: (1, i)}) for i, stamp in
                enumerate((10000000, 10000001, 20000000, 30000000))]
        result = match_edges(rows, NODES[0], [(480, 960, 512, None), (1440, 960, 512, 1)])
        self.assertEqual(result["unknown"], 2)
        self.assertIsNone(result["peak_wait_ns"])

    def test_edge_trace_must_match_the_declared_loss(self):
        audio = dict(system=dict(gaps=0, missing=0), microphone=dict(gaps=1, missing=512))
        line = "edge microphone 1000 2024 512 -\n"
        self.assertEqual(edges(line, audio)["microphone"], [(1000, 2024, 512, None)])
        for bad in ("", line + line, line.replace("512", "511")):
            with self.assertRaises(ValueError):
                edges(bad, audio)

    def test_encoder_progress_excludes_unfinished_lines(self):
        with tempfile.TemporaryFile() as f:
            f.write(b"frame=5\nfps=30\nframe=10")
            f.flush()
            self.assertEqual(frame_count(f), 5)
            f.write(b"0\n")
            f.flush()
            self.assertEqual(frame_count(f), 100)

    def test_placement_reverses_the_worker_without_assuming_contiguous_cpus(self):
        order = ["shared", "separate", "separate", "shared"] * 2
        self.assertEqual([placement({3, 7, 10}, mode, i)
                          for i, mode in enumerate(order, 1)],
                         [(3, 3), (3, 7), (3, 7), (3, 3),
                          (7, 7), (7, 3), (7, 3), (7, 7)])
        self.assertIsNone(placement({3}, "encode", 1))
        with self.assertRaises(ValueError):
            placement({3}, "shared", 1)
