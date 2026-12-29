import json
import unittest

from probe_schedule_report import summarize


def takes():
    rows = []
    for slot, shared in [(0, False), (0, True), (1, True), (1, False)]:
        other = slot if shared else 1-slot
        placement = f"cpus={slot}/{other} encoded=1800 load_us=24000000"
        second = [0]*6 + [188, 0, 0, 990000, 123, 100 + 10*shared, 90]
        series = [second.copy() for _ in range(60)]
        series[0][7:9] = [None]*2
        series[59][9:] = [None]*4
        rows.append(dict(slot=slot, shared_cpu=shared, pressure_quantum=256,
                         load=placement, series=series))
    return rows


def report(rows):
    return summarize("SCHEDULE " + json.dumps(r) for r in rows)


class ReportTests(unittest.TestCase):
    def test_exclude_the_same_indexes_and_keep_full_counts(self):
        rows = takes()
        rows[0]["series"][4][7:9] = [None, None]
        series = rows[1]["series"]
        series[4][:6] = [8, 8, 8, 1, 1, 8]
        series[5][7] = 1
        series[6][:6] = [2, 2, 2, 1, 0, 0]
        series[7][:6] = [4, 0, 0, 1, 2, 6]
        series[7][8] = 3
        result = report(reversed(rows))
        first, second = result["pairs"]
        self.assertEqual((first["matched"], second["matched"]), (57, 58))
        self.assertEqual(first["shared"]["seconds"], [54, 1, 1, 1])
        self.assertEqual(first["shared"]["xruns"], [1, 3])
        self.assertEqual(first["shared"]["matched_loss"], 6)
        self.assertEqual(first["shared"]["full_loss"], 14)
        self.assertEqual(first["shared"]["shared_loss"], 2)
        self.assertEqual(first["shared"]["confirmed"], 3)
        self.assertEqual((first["longer"], first["median_delta_us"]), (57, 10))

    def test_refuse_mixed_periods_missing_pairs_and_wrong_cpu(self):
        rows = takes()
        for bad in [rows[:-1], rows + [rows[0]],
                    [*rows[:-1], dict(rows[-1], pressure_quantum=128)],
                    [*rows[:-1], dict(rows[-1], load="cpus=1/2 encoded=12 load_us=120")]]:
            with self.assertRaises(ValueError):
                report(bad)

    def test_refuse_partial_or_impossible_samples(self):
        for index, value in [(0, 48001), (2, 1), (4, 1), (7, None), (9, 979999),
                             (10, None), (11, -2), (12, False)]:
            rows = takes()
            rows[1]["series"][8][index] = value
            with self.subTest(index=index), self.assertRaises(ValueError):
                report(rows)
        rows = takes()
        for second in rows[0]["series"]:
            second[7:9] = [None, None]
        with self.assertRaises(ValueError):
            report(rows)
