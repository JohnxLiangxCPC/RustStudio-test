"""Audit rejected captures without turning repeated driver stamps into a valid clock."""
import argparse
from collections import Counter
import json
from pathlib import Path

from full_hd_empty_schedule import bounds


NAMES = ("system", "microphone")


def count(n):
    if type(n) is not int or n < 0:
        raise ValueError("invalid observation count")
    return n


def overlap(take, window, name):
    index = window["exact"][name]
    partial = window["partial"][name]
    gaps = take["packets"][name]["gaps"]
    if (len(partial) != len(set(partial)) or any(count(i) >= len(gaps) for i in partial)):
        raise ValueError("invalid partial gap references")
    if index is None:
        return "partial" if partial else "none"
    if partial or count(index) >= len(gaps) or window["unique"] is not True:
        raise ValueError("invalid exact gap reference")
    gap = gaps[index]
    if not window["position"] == window["span"] == gap["driver_step"] == gap["prior_frames"] + gap["frames"]:
        raise ValueError("gap does not span the repeated clock window")
    return "exact"


def audit(take):
    if take["stage"] != "profile" or "cycles" in take or take["discontinuity"]["clock_step_ns"] != 0:
        raise ValueError("expected a rejected repeated-clock recording")
    data = take["discontinuity"]["unaligned"]
    windows = data["repeat_details"]
    totals = data["repeat_windows"]
    if count(data["omitted_windows"]) or not windows or len(windows) != count(totals["count"]):
        raise ValueError("need complete repeat windows")
    previous = edges = span = repeats = 0
    inside = Counter()
    groups = Counter()
    for window, timing in zip(windows, take["paired_workers"]["repeats"], strict=True):
        steps = window["steps"]
        start = count(window["offset_ns"])
        duration = count(window["span_ns"])
        if (start < previous or not duration or count(window["omitted"]) or len(steps) != count(window["edges"])
                or sum(count(s["elapsed_ns"]) for s in steps) != duration
                or sum(count(s["clock"]) for s in steps) != window["span"]
                or not steps[0]["elapsed_ns"] or not steps[-1]["elapsed_ns"]):
            raise ValueError("invalid or incomplete repeated clock steps")
        duplicates = sum(s["elapsed_ns"] == 0 for s in steps)
        if not duplicates:
            raise ValueError("missing repeated edge")
        previous = start + duration
        edges += len(steps)
        span += duration
        repeats += duplicates
        period = count(steps[0]["duration"])
        if not period or any(s["duration"] != period for s in steps):
            raise ValueError("changing period inside repeat window")
        sample = timing["whole"]
        waits = sample["pair"] if bounds(sample, period) else "unknown_unknown"
        match = tuple(overlap(take, window, name) for name in NAMES)
        rises = tuple(count(window["xruns"][name]) for name in NAMES)
        for name, delta in zip(NAMES, rises):
            inside[name] += delta
        groups[match, waits, tuple(n > 0 for n in rises)] += 1
    if ((edges, span, repeats) != (count(totals["edges"]), count(totals["span_ns"]), count(data["repeated_edges"]))
            or edges >= count(data["observations"]) or span > count(data["span_ns"])):
        raise ValueError("inconsistent repeated clock coverage")
    for name in NAMES:
        if (inside[name] != count(totals["xruns"][name])
                or inside[name]+count(data["outside_xruns"][name]) != count(data["xruns"][name])):
            raise ValueError("inconsistent xrun partition")
    local = data["local"]["mix_frames"]
    if (set(local) != {"flat", "two_rises", "other", "unknown"}
            or sum(map(count, local.values())) != count(take["capture"]["missing"])):
        raise ValueError("inconsistent mix coverage")
    return dict(continuous_clock=False, repeated_edges=repeats, windows=len(windows),
                inside=dict(inside), outside=data["outside_xruns"], mix_frames=local,
                groups=[dict(overlap=dict(zip(NAMES, match)), waits=pair, rise=dict(zip(NAMES, rises)), windows=n)
                        for (match, pair, rises), n in sorted(groups.items())])


def rejected(takes):
    result = []
    for i, take in enumerate(takes, 1):
        if take["stage"] == "complete" and "discontinuity" not in take:
            continue
        result.append(dict(take=i, **audit(take)))
    if not result:
        raise ValueError("no rejected captures with repeated timestamps")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(rejected(json.loads(args.report.read_bytes())["takes"]), indent=2))
    except (KeyError, TypeError, ValueError, IndexError, OSError) as exc:
        parser.error(str(exc))
