"""Compare a fixed load sample with the surrounding two-driver capture."""
from collections import Counter

from probe_drivers import INPUTS, verify
from worker_trace_pair import NODES


def extend(records, graph, bounds, row, original):
    from lite_steady import UPSTREAM, check_periods

    low, high = bounds
    if high - low < 18_000_000_000:
        raise ValueError("wide observation is too short")
    profile = dict(separate=row["second_driver"])
    cycles = verify(records, low, high, graph, profile, sequence=True, repeated=True, upstream=UPSTREAM)
    check_periods(row, profile["drivers"])
    for name in INPUTS:
        if not (cycles[name][0]["stamp"] < original[name][0]["stamp"]
                and cycles[name][-1]["stamp"] > original[name][-1]["stamp"]):
            raise ValueError("missing observations outside the load sample")
    return cycles


def sample_indices(ticks, original):
    """Match complete observations including counters, even with repeated stamps."""
    if len(original) < 2 or any(a["sequence"] >= b["sequence"] or a["stamp"] > b["stamp"]
                                for a, b in zip(ticks, ticks[1:])):
        raise ValueError("invalid profiler sequence")
    first, = [i for i, t in enumerate(ticks) if t["sequence"] == original[0]["sequence"]]
    last = first + len(original) - 1
    if first == 0 or last >= len(ticks)-1 or ticks[first:last+1] != original:
        raise ValueError("load sample changed within extended capture")
    return first, last


def deltas(ticks, key, first, last):
    values = [tick["inputs"].get(key) for tick in ticks]
    if any(type(v) is not int or v < 0 for v in values) or any(a > b for a, b in zip(values, values[1:])):
        raise ValueError("missing or decreasing wide counter")
    return [values[first]-values[0], values[last]-values[first], values[-1]-values[last]]


def partition(ticks, original, node, source, upstream):
    """Keep the following cycle required by scope() inside the same window."""
    first, last = sample_indices(ticks, original)
    counters = deltas(ticks, node, first, last)
    groups = {}
    for row in source["rows"]:
        if row["scope"] != "matched":
            continue
        a, b = row["ticks"]
        if not 0 <= a < b < len(ticks)-1:
            raise ValueError("invalid wide gap indices")
        if row["xruns"] != ticks[b]["inputs"][node]-ticks[a]["inputs"][node]:
            raise ValueError("gap delta changed within extended capture")
        if b+1 < first:
            phase = "before"
        elif a > last:
            phase = "after"
        elif first <= a and b+1 <= last:
            phase = "sample"
        else:
            phase = "boundary"
        wait = row["wait_ns"]
        kind = ("unknown" if wait is None else
                "long" if wait*48000 >= row["prior_frames"]*10**9 else "short")
        event = "rise" if row["xruns"] else "flat"
        groups.setdefault(phase, Counter())[kind+"_"+event] += 1

    return dict(span_ns=ticks[-1]["stamp"]-ticks[0]["stamp"], cycles=len(ticks),
                breaks=sum(b["sequence"] != a["sequence"]+1 for a, b in zip(ticks, ticks[1:])),
                xruns=counters, upstream={k: deltas(ticks, k, first, last) for k in upstream},
                gaps=groups)
