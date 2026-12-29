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


def mixed():
    from probe_schedule import interleaved
    rows = []
    for index, (slot, shared, period) in enumerate(interleaved()):
        row = next(r for r in takes() if (r["slot"], r["shared_cpu"]) == (slot, shared))
        row.update(batch="a"*32, index=index, pressure_quantum=period)
        rows.append(row)
    return rows


def compare(rows):
    from probe_schedule_report import compare_periods
    return compare_periods("SCHEDULE " + json.dumps(row) for row in rows)


class PeriodTests(unittest.TestCase):
    def test_one_common_mask_for_both_placements_and_periods(self):
        rows = mixed()
        rows[0]["series"][1][7:9] = [None]*2
        rows[1]["series"][2][9:] = [None]*4
        rows[2]["series"][3][7:9] = [None]*2
        rows[3]["series"][4][9:] = [None]*4
        rows[3]["series"][1][:6] = [4, 4, 4, 1, 1, 4]
        rows[3]["series"][5][:6] = [6, 0, 0, 1, 1, 6]
        rows[3]["series"][6][11] = 90
        rows[3]["series"][7][11] = 150
        first, second = compare(reversed(rows))
        self.assertEqual(first["excluded"], [0, 1, 2, 3, 4, 59])
        self.assertEqual((first["matched"], second["matched"]), (54, 58))
        shared = first["shared"]
        self.assertEqual(shared["128"]["matched_loss"], 6)
        self.assertEqual(shared["128"]["full_loss"], 10)
        self.assertEqual(shared["wait_us"], dict(median_delta=0, higher=1, lower=1))
        self.assertEqual(shared["lost"], dict(median_delta=0, higher=1, lower=0))

    def test_do_not_pool_independent_jobs_or_ignore_wrong_order(self):
        rows = mixed()
        for override in (dict(batch="b"*32), dict(batch=None), dict(index=False),
                         dict(index=2), dict(pressure_quantum=256),
                         dict(load="cpus=2/1 encoded=1800 load_us=1")):
            with self.subTest(override=override), self.assertRaises(ValueError):
                compare([dict(rows[0], **override), *rows[1:]])
        for bad in (rows[:-1], rows+[rows[0]]):
            with self.assertRaises(ValueError):
                compare(bad)
        rows[2]["load"] = "cpus=1/1 encoded=1800 load_us=5"
        with self.assertRaises(ValueError):
            compare(rows)

    def test_disjoint_available_seconds_are_not_paired(self):
        rows = mixed()
        for index in range(60):
            rows[index % 4]["series"][index][7:9] = [None]*2
        with self.assertRaisesRegex(ValueError, "no common seconds"):
            compare(rows)
