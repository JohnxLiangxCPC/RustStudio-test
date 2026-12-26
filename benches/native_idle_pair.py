"""Validate six ordered native idle reports and summarize the paired measurements."""
import argparse
import json
from pathlib import Path
from statistics import median

from native_idle import statistics

ORDER = ("lite", "obs", "obs", "lite", "lite", "obs")
METRICS = ("physical_footprint", "private_working_set")


def validate(row):
    if type(row) is not dict or row.get("metric") not in METRICS:
        raise ValueError("unknown memory metric")
    counters = ("logical_cpus", "elapsed_ns", "processes", "warmup_s", "cpu_ns",
                "memory_peak_bytes", "memory_p95_bytes")
    if any(type(row.get(field)) is not int for field in counters):
        raise ValueError("missing or invalid counters")
    samples = row.get("samples_bytes")
    if (type(samples) is not list or len(samples) != 300 or any(type(m) is not int for m in samples)
            or row["processes"] < 1 or row["warmup_s"] != 60
            or not 300_000_000_000 <= row["elapsed_ns"] < 301_000_000_000):
        raise ValueError("expected a 60 second warmup and 300 complete samples")
    window = row.get("window")
    if (type(window) is not list or len(window) != 2
            or any(type(d) is not int or d < 400 for d in window)):
        raise ValueError("invalid window dimensions")
    if type(row.get("cpu_host_percent")) not in (int, float):
        raise ValueError("invalid CPU value")
    derived = statistics(row["cpu_ns"], row["elapsed_ns"], row["logical_cpus"], samples)
    if any(row[k] != value for k, value in derived.items()):
        raise ValueError("inconsistent measurement summary")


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
    parser.add_argument("reports", type=Path, nargs=6, help="in order: lite obs obs lite lite obs")
    args = parser.parse_args()
    try:
        print(json.dumps(read_trials(args.reports)))
    except (OSError, ValueError) as error:
        parser.error(str(error))
