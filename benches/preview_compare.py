"""Compare unforced preview measurements without summing overlapping counter windows."""
import argparse
from collections import Counter
import json
from pathlib import Path

from preview_pressure import cases, period_cases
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


def summarize(rows, *, loaded, fixed_player=False):
    if fixed_player:
        loaded = True
        order = [(False, nice) for _, nice in period_cases()]
    else:
        order = cases() if loaded else [(flag, None) for flag in (False, True, True, False)]
    groups = {}
    owners = [sorted([ROLES["mic"], ROLES["system"]]), []] * 2
    for i, (row, (removed, nice)) in enumerate(zip(rows, order, strict=True)):
        if (row["stage"] != "complete" or row["observe_preview"] is not True or row["pauses"]
                or row["preview_restart"] is not removed or row["owners"] != owners or row["request"] != 960):
            raise ValueError("unexpected preview conditions")
        if fixed_player:
            if natural(row["extra_period"]) != period_cases()[i][0]:
                raise ValueError("unexpected player period")
        elif "extra_period" in row:
            raise ValueError("use --fixed-player for continuous playback trials")
        if loaded:
            slot = i // (len(order) // 2)
            actual = tuple(natural(row[k]) for k in ("load_case", "encoder_nice", "encoder_slot", "server_slot"))
            if actual != (i + 1, nice, slot, slot):
                raise ValueError("mismatched load condition")
        elif any(k in row for k in ("load_case", "encoder_nice", "server_slot", "encoder_slot")):
            raise ValueError("unexpected load")
        for phase, p in zip(("initial", "reopened"), row["previews"], strict=True):
            if fixed_player:
                period = row["extra_period"]
                if label(p["background_xruns"]) == "unavailable":
                    raise ValueError("missing background player counters")
            else:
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
    return fixed_comparison(rows, groups) if fixed_player else groups


def rate_change(first, second, route):
    """Compare new loss per observed second without rounding."""
    left = first["missing"][route] * second["elapsed_ns"]
    right = second["missing"][route] * first["elapsed_ns"]
    return "lower" if right < left else "higher" if right > left else "same"


def fixed_comparison(rows, groups):
    """Keep worker slot, nice and selection number fixed across the three requests."""
    pairs = {}
    for row in rows:
        for phase, p in zip(("initial", "reopened"), row["previews"], strict=True):
            match = (row["server_slot"], row["encoder_nice"], phase)
            periods = pairs.setdefault(match, {})
            if p["period"] in periods:
                raise ValueError("duplicate playback condition")
            periods[p["period"]] = p
    if len(pairs) != 8 or any(set(series) != {128, 256, 512} for series in pairs.values()):
        raise ValueError("missing playback condition")
    changes = {}
    for a, b in ((128, 256), (256, 512), (128, 512)):
        changes[f"{a}-{b}"] = {
            name: Counter(rate_change(series[a], series[b], i) for series in pairs.values())
            for i, name in enumerate(("system", "mic"))
        }
    for g in groups.values():
        # One millisecond is 48 stereo frames. Always normalize from counts and duration.
        g["missing_ms_per_second"] = [round(frames * 10**9 / (48 * g["elapsed_ns"]), 3)
                                      for frames in g["missing"]]
    return dict(groups=groups, matched_rates=changes)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--loaded", action="store_true")
    mode.add_argument("--fixed-player", action="store_true", help="compare the three retained player periods")
    args = parser.parse_args()
    try:
        result = summarize(json.loads(args.report.read_bytes()), loaded=args.loaded, fixed_player=args.fixed_player)
    except (KeyError, ValueError, TypeError, OSError) as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2))
