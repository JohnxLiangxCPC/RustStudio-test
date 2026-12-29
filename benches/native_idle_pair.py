"""Validate six ordered native idle reports and summarize the paired measurements."""
import argparse
import json
from pathlib import Path
from statistics import median

from native_idle import statistics

ORDER = ("lite", "obs", "obs", "lite", "lite", "obs")
METRICS = ("physical_footprint", "private_working_set")


def validate(row, *, calibration=False):
    if type(row) is not dict or row.get("metric") not in METRICS:
        raise ValueError("unknown memory metric")
    counters = ("logical_cpus", "elapsed_ns", "processes", "warmup_s", "cpu_ns",
                "memory_peak_bytes", "memory_p95_bytes")
    if any(type(row.get(field)) is not int for field in counters):
        raise ValueError("missing or invalid counters")
    samples = row.get("samples_bytes")
    warmup, seconds = (3, 5) if calibration else (60, 300)
    if (type(samples) is not list or len(samples) != seconds or any(type(m) is not int for m in samples)
            or row["processes"] < 1 or row["warmup_s"] != warmup
            or row["elapsed_ns"] // 1_000_000_000 != seconds):
        raise ValueError(f"expected a {warmup} second warmup and {seconds} complete samples")
    window = row.get("window")
    if (type(window) is not list or len(window) != 2
            or any(type(d) is not int or d < 400 for d in window)):
        raise ValueError("invalid window dimensions")
    if type(row.get("cpu_host_percent")) not in (int, float):
        raise ValueError("invalid CPU value")
    derived = statistics(row["cpu_ns"], row["elapsed_ns"], row["logical_cpus"], samples)
    if any(row[k] != value for k, value in derived.items()):
        raise ValueError("inconsistent measurement summary")


def calibrate(lite, obs):
    """Convert macOS outer frame sizes in points to a requested Lite inner size."""
    for row, app in ((lite, "lite"), (obs, "obs")):
        validate(row, calibration=True)
        if row["metric"] != "physical_footprint" or row.get("app", app) != app:
            raise ValueError("expected macOS Lite and OBS calibration samples in order")
    if lite["logical_cpus"] != obs["logical_cpus"]:
        raise ValueError("different logical CPU counts")
    inner = [default + target - actual for default, actual, target in
             zip((900, 600), lite["window"], obs["window"], strict=True)]
    if not (730 <= inner[0] <= 4096 and 500 <= inner[1] <= 2160):
        raise ValueError("calibrated Lite window outside benchmark limits")
    return dict(lite=lite["window"], obs=obs["window"], inner=inner,
                LITE_IDLE_INNER=f"{inner[0]}x{inner[1]}")


def summarize(trials):
    if len(trials) != len(ORDER):
        raise ValueError("expected three pairs")
    for row, app in zip(trials, ORDER):
        validate(row)
        if row.get("app") != app:
            raise ValueError("unexpected trial order")
        if (row["metric"], row["logical_cpus"]) != (trials[0]["metric"], trials[0]["logical_cpus"]):
            raise ValueError("different memory metrics or logical CPU counts")
    result = {}
    for app in ("lite", "obs"):
        runs = [r for r in trials if r["app"] == app]
        sizes = {tuple(r["window"]) for r in runs}
        if len(sizes) != 1:
            raise ValueError("inconsistent window dimensions for one application")
        result[app] = {field: median(r[field] for r in runs)
                       for field in ("cpu_host_percent", "memory_p95_bytes", "memory_peak_bytes")}
    result["same_window_size"] = trials[0]["window"] == trials[1]["window"]
    return result


def read_trials(paths):
    trials = []
    for app, path in zip(ORDER, paths, strict=True):
        row = json.loads(path.read_bytes())
        if type(row) is not dict or row.get("app", app) != app:
            raise ValueError("unexpected trial order")
        trials.append(dict(row, app=app))
    return dict(medians=summarize(trials), trials=trials)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--calibrate", action="store_true",
                        help="read two short macOS trials in order: lite obs")
    parser.add_argument("reports", type=Path, nargs="+", help="full trials in order: lite obs obs lite lite obs")
    args = parser.parse_args()
    try:
        if args.calibrate:
            if len(args.reports) != 2:
                parser.error("--calibrate requires exactly two short trials")
            print(json.dumps(calibrate(*(json.loads(p.read_bytes()) for p in args.reports))))
        else:
            if len(args.reports) != len(ORDER):
                parser.error("expected six full trials")
            print(json.dumps(read_trials(args.reports)))
    except (OSError, ValueError) as error:
        parser.error(str(error))
