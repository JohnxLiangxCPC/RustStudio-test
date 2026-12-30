"""Synthetic timing references for the per-window corrected pulse trend."""
import math
import statistics
import unittest

from pulse_pairs import offset_trend, pulse_report, pulse_trace, pulse_windows


def report(offsets):
    seconds = len(offsets)
    total = seconds*48000
    end = total-24000
    summary = (f"Input pulses: {seconds} pairs at 48000 Hz, system 24000..{end}, "
               f"mic minus system first {offsets[0]}, last {offsets[-1]}, min {min(offsets)}, "
               f"max {max(offsets)}, change {offsets[-1]-offsets[0]} frames")
    comparison = pulse_report(summary, seconds, total)
    result = dict(requested_seconds=seconds, mixed_frames=total, pulses=comparison,
                  system=dict(missing=0), microphone=dict(missing=0), both_missing=0)
    rows = []
    for i, delta in enumerate(offsets):
        onset = 24000+48000*i
        rows.append(f"Pulse pair {i}: system {onset}, microphone {onset+delta}")
        rows.append(f"Pulse second {i}: system missing 0, microphone missing 0, both missing 0")
    trace = pulse_trace("\n".join(rows), result)
    return comparison, pulse_windows(trace, total)


class PulseTrendTests(unittest.TestCase):
    def test_reversal_over_hour_with_identical_endpoints(self):
        comparison, rows = report([6*min(i, 3599-i)-1000 for i in range(3600)])
        self.assertEqual(comparison["relative_ppm"], 0)
        self.assertEqual(len(rows), 12)
        for i, row in enumerate(rows):
            trend = row["offset_trend"]
            self.assertEqual(trend["span_frames"], 299*48000)
            self.assertEqual(trend["slope_ppm"], 125 if i < 6 else -125)
            self.assertEqual(trend["slope_ppm"], trend["endpoint_ppm"])
            self.assertEqual(trend["rms_frames"], 0)
            self.assertEqual(trend["peak_residual_frames"], 0)
            self.assertEqual(trend["peak_pair"], i*300)

    def test_one_early_marker_preserves_global_index_and_sign(self):
        shifts = [0]*28800
        shifts[-2] = -480
        comparison, rows = report(shifts)
        self.assertEqual(comparison["relative_ppm"], 0)
        self.assertEqual(len(rows), 96)
        trend = rows[-1]["offset_trend"]
        self.assertEqual(trend["endpoint_ppm"], 0)
        self.assertEqual(trend["peak_pair"], 28798)
        self.assertLess(trend["peak_residual_frames"], -470)
        self.assertTrue(all(row["offset_trend"]["slope_ppm"] == 0 for row in rows[:-1]))

    def test_irregular_system_cadence_and_large_start(self):
        x = [1_360_000_000+t for t in (0, 45500, 94000, 144000, 190000)]
        offsets = [91, 88, 98, 119, 114]
        trend = offset_trend([dict(system=t) for t in x], offsets, 0, len(x))
        slope, intercept = statistics.linear_regression(x, offsets)
        residuals = [v-(intercept+t*slope) for t, v in zip(x, offsets)]
        self.assertAlmostEqual(trend["slope_ppm"], slope*1e6)
        self.assertAlmostEqual(trend["rms_frames"], math.sqrt(statistics.mean(r*r for r in residuals)))
        self.assertAlmostEqual(trend["peak_residual_frames"], max(residuals, key=abs))

    def test_equal_opposite_residuals_choose_first_pair(self):
        _, rows = report([100, -100, -100, 100])
        trend = rows[0]["offset_trend"]
        self.assertEqual(trend["peak_pair"], 0)
        self.assertEqual(trend["peak_residual_frames"], 100)
        self.assertEqual(trend["rms_frames"], 100)

    def test_single_excursion_in_a_full_window_and_one_extra_pair(self):
        _, (head, tail) = report([0]*150+[480]+[0]*150)
        self.assertEqual(head["offset_trend"]["peak_pair"], 150)
        self.assertGreater(head["offset_trend"]["peak_residual_frames"], 478)
        self.assertIsNone(tail["offset_trend"])

    def test_short_tail_is_unmeasured(self):
        for n in (1, 2):
            _, rows = report([10]*(300+n))
            self.assertIsNone(rows[-1]["offset_trend"])
        self.assertIsNone(offset_trend([], [], 0, 0))


class CodecTrendTests(unittest.TestCase):
    def test_use_same_system_clock_and_global_pair_indices(self):
        from pulse_pairs import decoded_windows

        pairs = [dict(system=i*48000, microphone=i*48000+250+i) for i in range(604)]
        trace = dict(pairs=pairs, missing_by_second=[dict(system=0, microphone=0)]*604)
        source = pulse_windows(trace, 604*48000)
        offsets = [250+i for i in range(604)]
        for i in range(300, 600):
            offsets[i] -= 2*(i-300)
        offsets[602] += 8
        a, b, c = decoded_windows(source, pairs, offsets)
        self.assertNotIn("codec_shift_trend", source[0])
        self.assertEqual(a["codec_shift_trend"]["slope_ppm"], 0)
        self.assertAlmostEqual(b["offset_trend"]["slope_ppm"], 1e6/48000)
        self.assertAlmostEqual(b["decoded_offset_trend"]["slope_ppm"], -1e6/48000)
        self.assertAlmostEqual(b["codec_shift_trend"]["slope_ppm"], -2e6/48000)
        self.assertEqual(b["codec_shift_frames"], dict(pair=599, change=-598))
        self.assertEqual(c["codec_shift_trend"]["peak_pair"], 602)

    def test_require_matching_pair_counts_and_preserve_short_tail(self):
        from pulse_pairs import decoded_windows

        pairs = [dict(system=i*48000, microphone=i*48000) for i in range(301)]
        trace = dict(pairs=pairs, missing_by_second=[dict(system=0, microphone=0)]*301)
        windows = pulse_windows(trace, 301*48000)
        with self.assertRaises(ValueError):
            decoded_windows(windows, pairs, [0]*300)
        _, tail = decoded_windows(windows, pairs, [0]*300+[3])
        self.assertIsNone(tail["codec_shift_trend"])
        self.assertIsNone(tail["decoded_offset_trend"])
        self.assertEqual(tail["codec_shift_frames"], dict(pair=300, change=3))


class DecodedStepTests(unittest.TestCase):
    def test_boundary_jump_is_owned_once_even_in_single_pair_tail(self):
        from pulse_pairs import decoded_windows

        pairs = [dict(system=48000*i, microphone=48000*i+90) for i in range(301)]
        pairs[-1]["system"] += 17
        pairs[-1]["microphone"] += 17-48
        trace = dict(pairs=pairs, missing_by_second=[dict(system=0, microphone=0)]*301)
        rows = pulse_windows(trace, 301*48000)
        head, tail = decoded_windows(rows, pairs, [90]*300+[45])
        self.assertEqual(head["peak_decoded_step"]["steps"], 299)
        self.assertEqual(head["peak_decoded_step"]["pair"], 1)
        self.assertEqual(tail["peak_decoded_step"], dict(steps=1, pair=300, system_span=48017,
                         corrected_frames=-48, decoded_frames=-45, codec_frames=3))
        self.assertIsNone(tail["decoded_offset_trend"])
        self.assertNotIn("peak_decoded_step", rows[1])

    def test_earliest_decoded_peak_keeps_its_actual_codec_component(self):
        from pulse_pairs import decoded_windows

        pairs = [dict(system=i*48000, microphone=i*48000+y) for i, y in enumerate((0, 8, 20, 16))]
        trace = dict(pairs=pairs, missing_by_second=[dict(system=0, microphone=0)]*4)
        row, = decoded_windows(pulse_windows(trace, 4*48000), pairs, [0, 10, 20, 18])
        self.assertEqual(row["peak_decoded_step"], dict(steps=3, pair=1, system_span=48000,
                         corrected_frames=8, decoded_frames=10, codec_frames=2))

    def test_first_single_pair_and_empty_tail_have_no_step(self):
        from pulse_pairs import decoded_windows

        pairs = [dict(system=24_000, microphone=24_030)]
        trace = dict(pairs=pairs, missing_by_second=[dict(system=0, microphone=0)]*301)
        a, b = decoded_windows(pulse_windows(trace, 301*48000), pairs, [31])
        self.assertIsNone(a["peak_decoded_step"])
        self.assertIsNone(b["peak_decoded_step"])
