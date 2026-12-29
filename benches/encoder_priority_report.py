"""Compare matched encoder nice settings without pooling unmatched capture trials."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
from statistics import median

from probe_pressure_placement import priority_cases


TRACKS = ("system", "microphone")
PHASES = ("before", "entry", "worker", "exit", "after")


def counts(*values):
    if any(type(x) is not int or x < 0 for x in values):
        raise ValueError("invalid counter")


def validate(row, plan):
    slot = (plan["attempt"] - 1) // plan["placement_block_size"]
    idle = plan["mode"] == "idle"
    expected = dict(worker_slot=slot, encoder_slot=None if idle else slot)
    for key in ("attempt", "mode", "pressure_quantum", "worker_nice"):
        expected[key] = plan[key]
    if not idle:
        expected["encoder_nice"] = plan["encoder_nice"]
    if ("error" in row or any(type(row[k]) is not type(v) or row[k] != v for k, v in expected.items())
            or idle and any(k in row for k in ("encoder", "encoder_nice", "encoded_frames"))):
        raise ValueError("unexpected trial or CPU assignment")

    worker = row["worker"]
    counts(*(worker[k] for k in ("inner_ns", "outer_ns", "cpu_ns", "wait_ns", "slices")))
    if not 0 < worker["inner_ns"] <= worker["outer_ns"] or worker["cpu_ns"] > worker["outer_ns"]:
        raise ValueError("invalid capture snapshot")
    if not idle:
        encoder = row["encoder"]
        counts(row["encoded_frames"], *(encoder[k] for k in ("inner_ns", "outer_ns", "cpu_ns", "active", "threads")))
        if (not row["encoded_frames"] or not 0 < encoder["active"] <= encoder["threads"]
                or not 0 < encoder["inner_ns"] <= encoder["outer_ns"] <= worker["inner_ns"]
                or not 0 < encoder["cpu_ns"] <= encoder["outer_ns"]):
            raise ValueError("invalid encoder snapshot")

    for name in TRACKS:
        inside, total = row["worker_xruns"][name], row["probe_xruns"][name]
        counts(inside, total)
        groups = row["xrun_intervals"][name]
        if groups.keys() != set(PHASES):
            raise ValueError("missing xrun phase")
        for group in groups.values():
            counts(group["xruns"], group["unpaired"])
            if group["unpaired"] > group["xruns"]:
                raise ValueError("unpaired xruns exceed total")
        if inside != groups["worker"]["xruns"] or total != sum(g["xruns"] for g in groups.values()):
            raise ValueError("inconsistent xrun totals")

    left, right, both = (row["missing"][k] for k in (*TRACKS, "both"))
    counts(left, right, both, row["any_missing"], row["exit"])
    if both > min(left, right) or left + right - both != row["any_missing"] or row["any_missing"] > 144000:
        raise ValueError("inconsistent mix loss")
    limited = row["stage"] == "trace-limit"
    rejected = row["exit"] == 1
    if (row["stage"] not in ("complete", "trace-limit") or row["exit"] not in (0, 1)
            or row["calibration"] != ("rejected" if rejected else "regular")
            or ("peak_change" in row) != (not limited and not rejected)
            or ("peak_change" in row and type(row["peak_change"]) is not int)
            or ("omitted_shared" in row) != limited):
        raise ValueError("inconsistent calibration evidence")
    if limited:
        omitted = row["omitted_shared"]
        counts(*omitted)
        if len(omitted) != 3 or max(omitted) > 48000 or sum(omitted) > both:
            raise ValueError("invalid omitted shared loss")


def compare(rows):
    """Calculate changes against nice 0 within each CPU and driver period."""
    groups = defaultdict(dict)
    controls = set()
    for row, plan in zip(rows, priority_cases(), strict=True):
        validate(row, plan)
        slot = row["worker_slot"]
        arm = str(row.get("encoder_nice", "idle"))
        if arm == "idle" and row["stage"] == "complete" and row["exit"] == 0:
            controls.add(slot)
        groups[slot, row["pressure_quantum"]][arm] = row
    if controls != {0, 1}:
        raise ValueError("missing calibrated idle control")

    totals = {}
    for arm in ("idle", "0", "10", "19"):
        samples = [group[arm] for group in groups.values()]
        totals[arm] = dict(
            median_wait_ns=median(r["worker"]["wait_ns"] for r in samples),
            encoded_frames=None if arm == "idle" else sum(r["encoded_frames"] for r in samples),
            worker_xruns=[sum(r["worker_xruns"][name] for r in samples) for name in TRACKS],
            probe_xruns=[sum(r["probe_xruns"][name] for r in samples) for name in TRACKS],
            affected=sum(r["any_missing"] > 0 for r in samples),
            any_missing=sum(r["any_missing"] for r in samples),
            both_missing=sum(r["missing"]["both"] for r in samples),
            rejected=sum(r["exit"] for r in samples),
            limited=sum(r["stage"] == "trace-limit" for r in samples))
    pairs = []
    for (slot, period), group in groups.items():
        base = group["0"]
        changes = {}
        for arm in ("10", "19"):
            row = group[arm]
            changes[arm] = dict(wait_ns=row["worker"]["wait_ns"] - base["worker"]["wait_ns"],
                                any_missing=row["any_missing"] - base["any_missing"],
                                encoded_frames=row["encoded_frames"] - base["encoded_frames"],
                                probe_xruns=[row["probe_xruns"][t] - base["probe_xruns"][t] for t in TRACKS])
        pairs.append(dict(worker_slot=slot, pressure_quantum=period, change=changes))
    return dict(totals=totals, pairs=pairs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    try:
        with args.report.open() as stream:
            result = compare(map(json.loads, stream))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        parser.error(str(error))
    print(json.dumps(result, separators=(",", ":")))


if __name__ == "__main__":
    main()
