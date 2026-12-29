"""Exercise the pressure history limit with a private driver and fixed capture request."""
import argparse
import json
from pathlib import Path
import subprocess

from probe_pressure import TraceLimit
from probe_relink import trial


def cases():
    block = [(q, nice) for q in (512, 256, 128) for nice in (0, 19)]
    return [dict(event="pulses", fixed=True, cut=None, trace_fixed=True, capture_frames=960,
                 stall="pressure", mode="shared", worker_nice=nice, pressure_quantum=quantum, attempt=i)
            for i, (quantum, nice) in enumerate(block + block[::-1], 1)]


def observe(binary, row):
    """Accept only a complete trial or an explicitly validated history overflow."""
    names = ("system", "microphone")
    try:
        trial(binary, row)
    except TraceLimit:
        if (row["stage"] != "trace-limit" or not row["aggregate_pulses"]
                or any(key in row for key in ("window", "offsets", "shared_scheduling", "extended"))):
            raise ValueError("inconsistent overflow evidence")
        worker = row["aggregate_profiles"]
        probe = row["aggregate_probe_profiles"]
    else:
        if row["stage"] != "complete" or not row["window"]:
            raise ValueError("missing complete pressure window")
        worker = {name: row[name]["profile"] for name in names}
        probe = row["extended"]["profiles"]
        row["xrun_intervals"] = {name: row["extended"][name]["xrun_intervals"] for name in names}
    for name in names:
        inner, outer = worker[name], probe[name]
        if (inner["quanta"] != [row["pressure_quantum"]] or inner["quanta"] != outer["quanta"]
                or inner["driver"] != outer["driver"] or inner["xruns"] > outer["xruns"]):
            raise ValueError("pressure driver or xrun interval mismatch")
    row["worker_xruns"] = {name: worker[name]["xruns"] for name in names}
    row["probe_xruns"] = {name: probe[name]["xruns"] for name in names}


def calibration_result(row, *, observe_rejections=False):
    """Record a validated rejection separately. Never use it as a calibrated control."""
    report = row["aggregate_pulses"] if row["stage"] == "trace-limit" else row["window"]
    rejected = row["exit"] == 1
    if (row["exit"] not in (0, 1) or report["trace"] != ("rejected" if rejected else "regular")
            or (rejected and any(k in row for k in ("offsets", "mix_age_ns")))):
        raise ValueError("inconsistent calibration status")
    row["calibration"] = report["trace"]
    if rejected and row["worker_nice"] == 0 and not observe_rejections:
        raise ValueError("normal-priority pulse calibration rejected")


def is_control(row):
    return (row["stage"] == "complete" and row["worker_nice"] == 0
            and row["calibration"] == "regular" and row["exit"] == 0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--observe-rejections", action="store_true",
                        help="measure explicitly rejected trains at both priorities without treating them as controls")
    args = parser.parse_args()
    binary = args.binary.resolve(strict=True)
    rows = cases()
    failures = 0
    fields = ("attempt", "pressure_quantum", "worker_nice", "stage", "exit", "calibration", "error", "worker",
              "encoded_frames", "worker_xruns", "probe_xruns", "xrun_intervals", "trace_limit", "aggregate_pulses", "window")
    for row in rows:
        try:
            observe(binary, row)
            calibration_result(row, observe_rejections=args.observe_rejections)
        except (ValueError, RuntimeError, KeyError, subprocess.SubprocessError) as error:
            row["error"] = str(error)[:100]
            failures += 1
        print(json.dumps({key: row[key] for key in fields if key in row}, separators=(",", ":")), flush=True)
    if failures:
        raise SystemExit(f"{failures} invalid pressure trials")
    if not any(row["stage"] == "trace-limit" for row in rows):
        raise SystemExit("no bounded trace overflow observed")
    if not any(is_control(row) for row in rows):
        raise SystemExit("no complete normal-priority control")


if __name__ == "__main__":
    main()
