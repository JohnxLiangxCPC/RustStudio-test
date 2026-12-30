"""Separate the sampled workload from its lead-in, shutdown and recovery."""
from collections import Counter

from lite_steady_phases import classify


def windows(bounds):
    opened, first, last, stopping, stopped, end = bounds
    if not opened < first < last <= stopping <= stopped < end:
        raise ValueError("invalid external load boundaries")
    return dict(opening=(opened, first), sample=(first, last), check=(last, stopping),
                stop=(stopping, stopped), tail=(stopped, end))


def overlap(trace, missing, intervals, omitted):
    """Count each missing frame once. Never infer an unseen gap's position."""
    if omitted or not trace or not trace["complete"]:
        return {"unlocated": missing} if missing else {}
    totals = Counter()
    for span in trace["spans"]:
        start = span["start"]
        end = start + span["frames"]
        cuts = {start, end}
        for a, b, _ in intervals:
            if a < end and b > start:
                cuts.update((max(start, a), min(end, b)))
        edges = sorted(cuts)
        for left, right in zip(edges, edges[1:]):
            keys = [key for a, b, key in intervals if a <= left < b]
            group = ("outside_gaps" if not keys else
                     keys[0] if len(keys) == 1 else "multiple")
            totals[group] += right-left
    if sum(totals.values()) != missing:
        raise ValueError("inconsistent loss coverage across load phases")
    return dict(totals)


def partition(ticks, node, source, trace, missing, bounds):
    """Classify full xrun edges and require the extra cycle used to match a gap."""
    phases = windows(bounds)
    rises, gaps, waits, unknown = Counter(), Counter(), Counter(), Counter()
    if not ticks or ticks[0]["stamp"] < bounds[0] or ticks[-1]["stamp"] > bounds[-1]:
        raise ValueError("observations outside the load trial")
    for a, b in zip(ticks, ticks[1:]):
        delta = b["inputs"][node] - a["inputs"][node]
        step = b["sequence"] - a["sequence"]
        if step <= 0 or delta < 0 or a["stamp"] > b["stamp"]:
            raise ValueError("inconsistent capture counters")
        if delta:
            key = classify(phases, a["stamp"], b["stamp"]) if step == 1 else "skipped"
            rises[key] += delta
    spans = []
    for row in source["rows"]:
        key = "unmatched"
        if row["scope"] == "matched":
            a, b = row["ticks"]
            if not 0 <= a < b < len(ticks)-1:
                raise ValueError("invalid matched load gap")
            key = classify(phases, ticks[a]["stamp"], ticks[b+1]["stamp"])
            wait = row["wait_ns"]
            if wait is None:
                unknown[key] += 1
            elif wait*48000 >= row["prior_frames"]*10**9:
                waits[key] += 1
        gaps[key] += 1
        start = row["start"]
        spans.append((start, start+row["frames"], key))
    omitted = source["omitted"]
    if omitted:
        gaps["omitted"] = omitted
    return dict(xruns=dict(rises), gaps=dict(gaps), long_waits=dict(waits),
                unmeasured_waits=dict(unknown), mix=overlap(trace, missing, spans, omitted))
