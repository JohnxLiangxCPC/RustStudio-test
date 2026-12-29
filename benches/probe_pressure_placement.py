"""Compare three CPU placements with the same PipeWire quantum and capture priority."""
import argparse
import json
import os
from pathlib import Path
import subprocess

from probe_pressure_limits import calibration_result, is_control, observe


MODES = ("idle", "separate", "shared")


def cases():
    block = []
    for index, quantum in enumerate((512, 256, 128)):
        for nice in (0, 19):
            # Rotate the first arm, then mirror the entire schedule on CPU B.
            start = (index + int(nice != 0)) % len(MODES)
            block.extend((quantum, nice, mode) for mode in MODES[start:] + MODES[:start])
    return [dict(event="pulses", fixed=True, cut=None, trace_fixed=True, capture_frames=960,
                 stall="pressure", mode=mode, worker_nice=nice, pressure_quantum=q,
                 placement_block_size=len(block), attempt=i)
            for i, (q, nice, mode) in enumerate(block + block[::-1], 1)]


def priority_cases():
    """Keep capture at nice 0 and vary only the competing process on the same CPU."""
    block = []
    for i, quantum in enumerate((512, 256, 128)):
        arms = [None, 0, 10, 19]
        block.extend((quantum, nice) for nice in arms[i:] + arms[:i])
    rows = []
    for attempt, (quantum, nice) in enumerate(block + block[::-1], 1):
        row = dict(event="pulses", fixed=True, cut=None, trace_fixed=True, capture_frames=960,
                   stall="pressure", mode="idle" if nice is None else "shared", worker_nice=0,
                   pressure_quantum=quantum, placement_block_size=len(block), attempt=attempt)
        if nice is not None:
            row["encoder_nice"] = nice
        rows.append(row)
    return rows


def measurement(row):
    """Export only relative placement, counts and durations, never raw clock stamps."""
    mode = row["mode"]
    slot = (row["attempt"]-1) // row["placement_block_size"]
    expected = {"idle": None, "separate": 1-slot, "shared": slot}
    if slot not in (0, 1) or row["worker_slot"] != slot or row["encoder_slot"] != expected[mode]:
        raise ValueError("unexpected CPU placement")
    worker = row["worker"]
    if not 0 < worker["inner_ns"] <= worker["outer_ns"]:
        raise ValueError("invalid worker observation")
    if mode == "idle":
        if "encoder" in row or "encoded_frames" in row:
            raise ValueError("unexpected encoder on idle control")
    else:
        encoder = row["encoder"]
        if (row["encoded_frames"] <= 0 or not 0 < encoder["active"] <= encoder["threads"]
                or not 0 < encoder["inner_ns"] <= encoder["outer_ns"] <= worker["inner_ns"]
                or not 0 < encoder["cpu_ns"] <= encoder["outer_ns"]):
            raise ValueError("invalid pinned encoder observation")
    fields = ("attempt", "mode", "worker_slot", "encoder_slot", "pressure_quantum", "worker_nice",
              "exit", "stage", "calibration", "worker", "encoder", "encoder_nice", "encoded_frames",
              "worker_xruns", "probe_xruns", "xrun_intervals")
    result = {k: row[k] for k in fields if k in row}
    if row["stage"] == "trace-limit":
        limit = row["trace_limit"]
        pulse = row["aggregate_pulses"]
        result["missing"] = dict(system=limit["system"]["missing"], microphone=limit["microphone"]["missing"],
                                 both=limit["shared"]["frames"])
        result["omitted_shared"] = pulse["omitted_shared_by_second"]
    else:
        pulse = row["window"]
        result["missing"] = pulse["missing"]
        if row["calibration"] == "regular":
            result["peak_change"] = pulse["peak_change"]
    result["any_missing"] = pulse["any_missing"]
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--encoder-priority", action="store_true",
                        help="compare idle and shared FFmpeg nice 0, 10 and 19 at fixed capture priority")
    args = parser.parse_args()
    binary = args.binary.resolve(strict=True)
    pair = sorted(os.sched_getaffinity(0))[:2]
    if len(pair) != 2:
        parser.error("two logical CPUs required")
    failures = 0
    controls = set()
    for row in priority_cases() if args.encoder_priority else cases():
        try:
            if sorted(os.sched_getaffinity(0))[:2] != pair:
                raise RuntimeError("CPU pair changed")
            observe(binary, row)
            calibration_result(row, observe_rejections=True)
            result = measurement(row)
            if row["mode"] == "idle" and is_control(row):
                controls.add(row["worker_slot"])
        except (ValueError, RuntimeError, KeyError, OSError, subprocess.SubprocessError) as error:
            failures += 1
            result = {k: row.get(k) for k in ("attempt", "stage", "mode", "pressure_quantum", "worker_nice", "encoder_nice", "exit")}
            result["error"] = str(error)[:100]
        print(json.dumps(result, separators=(",", ":")), flush=True)
    if failures or controls != {0, 1}:
        raise SystemExit(f"{failures} invalid placement trials, {len(controls)} CPUs with calibrated idle controls")


if __name__ == "__main__":
    main()
