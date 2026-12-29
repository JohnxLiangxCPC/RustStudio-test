import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from native_idle_pair import ORDER, calibrate, read_trials, summarize, validate


def trial(i, app):
    return dict(app=app, metric="physical_footprint", logical_cpus=4, window=[900, 600], processes=1,
                warmup_s=60, elapsed_ns=300_000_000_000, cpu_ns=12_000_000_000 * i, cpu_host_percent=i,
                samples_bytes=list(range(1 + i, 301 + i)), memory_p95_bytes=285 + i,
                memory_peak_bytes=300 + i)


class NativeIdlePairs(unittest.TestCase):
    def setUp(self):
        self.rows = [trial(i, app) for i, app in enumerate(ORDER)]

    def test_report_files_keep_raw_data_and_medians(self):
        with TemporaryDirectory() as directory:
            paths = [Path(directory) / str(i) for i in range(6)]
            for row, path in zip(self.rows, paths):
                path.write_text(json.dumps({k: v for k, v in row.items() if k != "app"}))
            report = read_trials(paths)
            self.assertEqual(report["trials"], self.rows)
            result = report["medians"]
            self.assertEqual(result["lite"], dict(cpu_host_percent=3, memory_p95_bytes=288, memory_peak_bytes=303))
            self.assertEqual(result["obs"], dict(cpu_host_percent=2, memory_p95_bytes=287, memory_peak_bytes=302))
            self.assertTrue(result["same_window_size"])
            paths[0].write_text(json.dumps(self.rows[1]))
            with self.assertRaisesRegex(ValueError, "order"):
                read_trials(paths)

    def test_short_or_corrupt_trials_never_enter_the_summary(self):
        row = self.rows[0]
        for change in [dict(warmup_s=3), dict(samples_bytes=[1] * 299), dict(memory_peak_bytes=299),
                       dict(memory_p95_bytes=284), dict(cpu_host_percent=0.03), dict(logical_cpus=0),
                       dict(elapsed_ns=299_999_999_999), dict(elapsed_ns=301_000_000_000), dict(processes=0),
                       dict(window=[10, 10]), dict(cpu_ns=True), dict(samples_bytes=[True] + list(range(2, 301)))]:
            with self.subTest(keys=change.keys()), self.assertRaises(ValueError):
                validate(dict(row, **change))

    def test_incompatible_runs_are_rejected(self):
        for change in [dict(metric="private_working_set"), dict(logical_cpus=8), dict(app="obs"),
                       dict(window=[1280, 720])]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                summarize([dict(self.rows[0], **change)] + self.rows[1:])
        with self.assertRaisesRegex(ValueError, "pairs"):
            summarize(self.rows[1:])

    def test_calibration_uses_short_mac_trials_and_excludes_them_from_medians(self):
        lite = dict(self.rows[0], window=[900, 628], warmup_s=3, elapsed_ns=5_000_000_000,
                    samples_bytes=[100]*5, memory_p95_bytes=100, memory_peak_bytes=100)
        obs = dict(lite, app="obs", window=[1086, 757])
        self.assertEqual(calibrate(lite, obs), dict(lite=[900, 628], obs=[1086, 757],
                                                    inner=[1086, 729], LITE_IDLE_INNER="1086x729"))
        for other in (self.rows[1], lite, dict(obs, window=[729, 757]), dict(obs, window=[900, 2189]),
                      dict(obs, metric="private_working_set"), dict(obs, logical_cpus=8),
                      dict(obs, elapsed_ns=6_000_000_000), dict(obs, memory_peak_bytes=101)):
            with self.assertRaises(ValueError):
                calibrate(lite, other)
        with self.assertRaises(ValueError):
            summarize([lite]+self.rows[1:])

    def test_saved_apple_silicon_idle_pair_calibration_and_measurements(self):
        path = Path(__file__).resolve().parents[1]/"docs"/"measurements"/"idle-macos-arm64-20261229.json"
        report = json.loads(path.read_bytes())
        host = report["metadata"]["Host"]
        calibration = report["metadata"]["Calibration"]
        self.assertEqual((host["system"], host["machine"]), ("Darwin", "arm64"))
        self.assertRegex(host["binary"], r"^[0-9a-f]{64}$")
        self.assertEqual(report["revision"], "9867ac51697f2ab78578db90534074b98a5296ea")
        self.assertTrue(report["job"].endswith("/runs/52536739525/job/162543828328"))
        self.assertEqual(calibration, dict(lite=[900, 632], obs=[903, 628], inner=[903, 596],
                                           LITE_IDLE_INNER="903x596"))
        trials = report["trials"]
        self.assertEqual([row["index"] for row in trials], list(range(2, 8)))
        self.assertEqual(summarize(trials), report["medians"])
        self.assertTrue(report["medians"]["same_window_size"])
        for row in trials:
            self.assertEqual(row["window"], calibration["obs"])
            self.assertEqual((row["logical_cpus"], row["processes"], row["metric"]),
                             (3, 1, "physical_footprint"))
            self.assertEqual(row["memory_p95_bytes"], sorted(row["samples_bytes"])[284])
            self.assertAlmostEqual(row["cpu_host_percent"], 100 * row["cpu_ns"] / (3 * row["elapsed_ns"]),
                                   delta=0.0000005)
        self.assertEqual(report["medians"]["lite"], dict(cpu_host_percent=0.000581,
                         memory_p95_bytes=36686016, memory_peak_bytes=36686016))
        self.assertEqual(report["medians"]["obs"], dict(cpu_host_percent=8.477762,
                         memory_p95_bytes=79694912, memory_peak_bytes=79956992))

    def test_distinct_app_sizes_remain_explicit(self):
        for row in self.rows:
            if row["app"] == "obs":
                row["window"] = [1280, 720]
        self.assertFalse(summarize(self.rows)["same_window_size"])
