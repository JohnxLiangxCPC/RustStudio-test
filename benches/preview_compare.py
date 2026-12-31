"""Compare unforced preview measurements without summing overlapping counter windows."""
import argparse
from collections import Counter
import json
from pathlib import Path

from preview_pressure import cases
from preview_watch import ROLES


def natural(x):
    if type(x) is not int or x < 0:
        raise ValueError("expected a nonnegative integer")
    return x


def label(bounds, period=None):
    if bounds is None and period is None:
        return "unavailable"
    if (not isinstance(bounds, list) or len(bounds) != 2
            or natural(bounds[1]) < natural(bounds[0])):
        raise ValueError("invalid measurement bounds")
    threshold = 1 if period is None else (period * 10**9 + 47999) // 48000
    return "yes" if bounds[0] >= threshold else "no" if bounds[1] < threshold else "uncertain"


def check_window(window, period):
    if len(window["missing"]) != 2 or set(window["xruns"]) != set(ROLES):
        raise ValueError("missing input or xrun counter")
    for n in window["missing"]:
        natural(n)
    if set(window["runnable_wait_ns"]) != {"capture", "server"}:
        raise ValueError("missing scheduling counter")
    signals = {name: label(v, period) for name, v in window["runnable_wait_ns"].items()}
    for name, bound in window["xruns"].items():
        signals[name] = label(bound)
        if name in ("system", "mic") and bound is None:
            raise ValueError("input xrun unavailable")
    return signals


def preview(p, period):
    if p["period"] != period or p["readings"] != 121 or len(p["intervals"]) != 120:
        raise ValueError("unexpected period or observation count")
    check_window(p, period)
    start = 0
    totals = [0, 0]
    for item in p["intervals"]:
        signals = check_window(item, period)
        if natural(item["end_ns"]) <= start:
            raise ValueError("reversed observation")
        totals = [x + y for x, y in zip(totals, item["missing"], strict=True)]
        yield bool(any(item["missing"])), item["end_ns"] - start, signals
        start = item["end_ns"]
    last = [natural(x) + y for x, y in zip(p["initial_missing"], totals, strict=True)]
    if start != p["elapsed_ns"] or totals != p["missing"] or last != p["last_missing"]:
        raise ValueError("inconsistent preview totals")


def summarize(rows, *, loaded):
    order = cases() if loaded else [(flag, None) for flag in (False, True, True, False)]
    groups = {}
    owners = [sorted([ROLES["mic"], ROLES["system"]]), []] * 2
    for i, (row, (removed, nice)) in enumerate(zip(rows, order, strict=True)):
        if (row["stage"] != "complete" or row["observe_preview"] is not True or row["pauses"]
                or row["preview_restart"] is not removed or row["owners"] != owners or row["request"] != 960):
            raise ValueError("unexpected preview conditions")
        if loaded:
            if (row["load_case"], row["encoder_nice"], row["encoder_slot"], row["server_slot"]) != (
                    i + 1, nice, i // 4, i // 4):
                raise ValueError("mismatched load condition")
        elif any(k in row for k in ("load_case", "encoder_nice", "server_slot", "encoder_slot")):
            raise ValueError("unexpected load")
        for phase, p in zip(("initial", "reopened"), row["previews"], strict=True):
            period = 512 if phase == "reopened" and removed else 128
            key = f"{phase}-{period}" + (f"-nice{nice}" if loaded else "")
            g = groups.setdefault(key, dict(previews=0, missing=[0, 0], elapsed_ns=0, repeated_stamps=0,
                                            loss={}, clear={}))
            for loss, ns, counts in preview(p, period):
                bucket = g["loss" if loss else "clear"]
                bucket["windows"] = bucket.get("windows", 0) + 1
                bucket["elapsed_ns"] = bucket.get("elapsed_ns", 0) + ns
                for k, state in counts.items():
                    bucket.setdefault(k, Counter())[state] += 1
            g["previews"] += 1
            g["elapsed_ns"] += p["elapsed_ns"]
            g["repeated_stamps"] += natural(p["repeated_stamps"])
            g["missing"] = [x + y for x, y in zip(g["missing"], p["missing"], strict=True)]
            if loaded:
                if not natural(p["encoder_progress"]):
                    raise ValueError("encoder stopped")
                g["encoder_progress"] = g.get("encoder_progress", 0) + p["encoder_progress"]
    return groups


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--loaded", action="store_true")
    args = parser.parse_args()
    try:
        result = summarize(json.loads(args.report.read_bytes()), loaded=args.loaded)
    except (KeyError, ValueError, TypeError, OSError) as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2))
