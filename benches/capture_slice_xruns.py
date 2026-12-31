"""Count PipeWire follower increments at and after each timestamp gap exactly once."""
import argparse
from collections import Counter
import json
from pathlib import Path

from capture_slice_report import compare, measure, recording_conditions
from full_hd_repeat_report import audit


PHASES = ("before", "entry", "worker", "exit", "after")
TRACKS = ("system", "microphone")


def number(value):
    if type(value) is not int or value < 0:
        raise ValueError("expected a nonnegative integer")
    return value


def partition(track):
    """Use a driver's cycle indices, not the mix position, to identify a transition."""
    parts = track["xrun_intervals"]
    totals = Counter()
    for phase in PHASES:
        data = parts[phase]
        if number(data["unpaired"]) > number(data["xruns"]):
            raise ValueError("unpaired increments exceed observed increments")
        totals["profile"] += data["xruns"]
        totals["unpaired"] += data["unpaired"]
    if (totals["profile"] != number(track["xruns"])
            or parts["worker"]["xruns"] != number(track["worker_xruns"])):
        raise ValueError("xrun totals disagree")
    totals["worker"] = track["worker_xruns"]
    spans = {}
    for i, gap in enumerate(track["gaps"]):
        if "returning" in gap or "before" in gap:
            left, right = number(gap["before"]), number(gap["returning"])
            if left >= right:
                raise ValueError("invalid driver span")
            spans[i] = left, right

    # A sparse record crossing a missed observation gives no unique edge.
    rises = {}
    last = count = unknown = 0
    for rise in track["rises"]:
        a, b, delta = (number(rise[k]) for k in ("first", "last", "delta"))
        if a < last or b <= a or not delta:
            raise ValueError("overlapping or empty counter change")
        last = b
        count += delta
        if "gaps" not in rise:
            unknown += delta
            continue
        owners = [i for i, (left, right) in spans.items() if left < b <= right]
        if b != a+1 or rise["gaps"] != owners:
            raise ValueError("counter ownership disagrees with gaps")
        rises[b] = delta
    if count != totals["profile"] or unknown != totals["unpaired"]:
        raise ValueError("incomplete counter history")

    used = set()
    for index, gap in enumerate(track["gaps"]):
        window = gap.get("return_window")
        if window is None:
            totals["incomplete"] += 1
            continue
        if index not in spans or not gap["aligned"]:
            raise ValueError("unverified return span")
        left, right = spans[index]
        if gap["xrun_delta"] is not None:
            bounded = sum(r["delta"] for r in track["rises"] if left <= r["first"] and r["last"] <= right)
            if bounded != number(gap["xrun_delta"]):
                raise ValueError("gap counter disagrees with transition history")
        observed = []
        for offset, label in enumerate(("returning", "following")):
            edge = window[label]
            if edge is None:
                continue
            cycle = right + offset
            owners = [i for i, (start, end) in spans.items() if start < cycle <= end]
            if cycle in used or owners != ([] if offset else [index]):
                raise ValueError("ambiguous return transition")
            used.add(cycle)
            delta = number(edge["delta"])
            if (delta != rises.get(cycle, 0) or type(edge["in_worker"]) is not bool
                    or any(r["first"] < cycle <= r["last"] for r in track["rises"] if "gaps" not in r)):
                raise ValueError("unverified counter transition")
            totals[label] += delta
            if edge["in_worker"]:
                totals["worker_"+label] += delta
            observed.append(delta)
        if len(observed) != 2:
            totals["incomplete"] += 1
        else:
            pattern = ("flat", "return_only", "next_only", "both")[(observed[0] > 0) + 2*(observed[1] > 0)]
            totals[pattern] += 1
            if right-left == 2 and gap["frames"] == gap["prior_frames"] == 128:
                totals["one_packet"] += 1
                totals["one_packet_both"] += int(pattern == "both")

    totals["other"] = count - unknown - totals["returning"] - totals["following"]
    totals["worker_other"] = (totals["worker"] - parts["worker"]["unpaired"]
                              - totals["worker_returning"] - totals["worker_following"])
    if not 0 <= totals["worker_other"] <= totals["other"]:
        raise ValueError("return transitions exceed their observation interval")
    totals["worker_unpaired"] = parts["worker"]["unpaired"]
    return {k: totals[k] for k in (
        "profile", "returning", "following", "unpaired", "other", "worker", "worker_returning",
        "worker_following", "worker_unpaired", "worker_other", "flat", "return_only", "next_only",
        "both", "incomplete", "one_packet", "one_packet_both")}


def individual(takes):
    """Report each original position without aggregating across a broken order."""
    if not takes:
        raise ValueError("no recordings")
    rows = []
    for i, take in enumerate(takes, 1):
        if take["stage"] == "profile":
            mode, _, media = recording_conditions(take)
            if take.get("gap_trace") is not True or take.get("profiler") is False:
                raise ValueError("expected a traced recording")
            detail = audit(take)
        else:
            mode, _, media = measure(take)
            detail = dict(continuous_clock=True, **{name: partition(take["cycles"][name]) for name in TRACKS})
        rows.append(dict(take=i, mode=mode, missing_frames=media["missing"], shared_frames=media["shared"],
                         **detail))
    return rows


def report(takes):
    comparison = compare(takes)
    results = {}
    for take in takes:
        mode = take["capture_slice"]["mode"]
        group = results.setdefault(mode, {name: Counter() for name in TRACKS})
        for name in TRACKS:
            group[name].update(partition(take["cycles"][name]))
    for mode, group in results.items():
        group["missing_frames"] = comparison[mode]["missing"]
        group["shared_frames"] = comparison[mode]["shared"]
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--per-take", action="store_true",
                        help="show separate observations including rejected repeat windows, without pooling")
    args = parser.parse_args()
    try:
        analyze = individual if args.per_take else report
        print(json.dumps(analyze(json.loads(args.report.read_bytes())["takes"]), indent=2))
    except (KeyError, TypeError, ValueError, IndexError, OSError) as exc:
        parser.error(str(exc))
