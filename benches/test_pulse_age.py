"""Validate optional timing rows without any PipeWire or application dependency."""
import unittest

from pulse_age import read_mix_ages


class AgeRows(unittest.TestCase):
    def test_missing_measurements_preserve_pair_positions(self):
        pairs = [(0, 0), (48000, 48000)]
        self.assertIsNone(read_mix_ages("Pulse second 0", pairs))
        first = "Pulse mix age 0: unavailable\n"
        second = "Pulse mix age 1: unavailable"
        result = read_mix_ages(first + second, pairs)
        self.assertEqual(result["pairs_ns"], [None, None])
        self.assertEqual(result["summary_ns"], dict(available=0, unavailable=2, system=None, microphone=None))
        result = read_mix_ages(first + "Pulse mix age 1: system -8 ns, microphone -8 ns", pairs)
        self.assertEqual(result["pairs_ns"], [None, [-8, -8]])
        self.assertEqual(result["summary_ns"]["system"]["min"], -8)
        self.assertEqual(result["summary_ns"]["unavailable"], 1)

    def test_nearest_rank_keeps_channels_separate(self):
        pairs = [(48000*i + 479, 48000*i + 480) for i in range(20)]
        rows = [f"Pulse mix age {i}: system {20-i} ns, microphone {i-5} ns" for i in range(20)]
        result = read_mix_ages("\n".join(rows), pairs)
        self.assertEqual(result["summary_ns"]["system"], dict(min=1, p50=10, p95=19, max=20))
        self.assertEqual(result["summary_ns"]["microphone"], dict(min=-5, p50=4, p95=13, max=14))

    def test_require_all_indexes_and_signed_range(self):
        row = "Pulse mix age 0: system 0 ns, microphone 0 ns"
        for bad in [row, row + "\n" + row, row + "\nPulse mix age 1: unavailable!",
                    row.replace("system 0", f"system {2**63}") + "\nPulse mix age 1: unavailable",
                    row.replace("microphone 0", f"microphone {-2**63-1}") + "\nPulse mix age 1: unavailable"]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                read_mix_ages(bad, [(0, 480), (48000, 48480)])
        with self.assertRaises(ValueError):
            read_mix_ages(row, [])

    def test_same_block_rounding(self):
        row = "Pulse mix age 0: system 20834 ns, microphone 0 ns"
        self.assertEqual(read_mix_ages(row, [(1, 2)])["pairs_ns"], [[20834, 0]])
        with self.assertRaises(ValueError):
            read_mix_ages(row.replace("20834", "20835"), [(1, 2)])
