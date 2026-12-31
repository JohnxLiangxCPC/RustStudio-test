"""Locate the first missing frame of each submitted run on its own driver."""
from bisect import bisect_right
from collections import Counter
import re

from pipewire_cycles import ticks as frame


def mix_origin(text, names):
    """Recover the common mix origin only in memory, from a raw graph cycle."""
    value = None
    for name in names:
        cycles = re.findall(rf"^{name} gap cycles: (\d+) to \d+, missing \d+ input frames$", text, re.M)
        prefix = f"Private mix anchor {name}: "
        lines = [line for line in text.splitlines() if line.startswith(prefix)]
        if not cycles and not lines:
            continue
        if not cycles or len(lines) != 1 or not (match := re.fullmatch(
                r"(-?[0-9]{1,20}) frames from first gap cycle", lines[0][len(prefix):])):
            raise ValueError("missing or invalid private mix anchor")
        cycle = int(cycles[0])
        candidate = cycle+int(match[1])
        if not (0 < cycle < 2**64 and 0 < candidate < 2**64 and value in (None, candidate)):
            raise ValueError("inconsistent private mix anchors")
        value = candidate
    return value


def _deltas(counters, starts, used):
    """Count each observed counter change once, even at a shared endpoint."""
    totals = {key: [0]*len(counters[0]) for key in ("left", "between", "right", "shared", "other")}

    def add(key, first, last):
        for k, (a, b) in enumerate(zip(counters[first], counters[last], strict=True)):
            totals[key][k] += b-a

    for i, first in enumerate(starts[:-1]):
        last = starts[i+1]-1
        if first != last:
            # A repeated group can end one onset interval and start the next.
            left, right = i in used, i-1 in used
            key = "shared" if left and right else "left" if left else "right" if right else "other"
            add(key, first, last)
        if last+1 < len(counters):
            add("between" if i in used else "other", last, last+1)
    for k, (a, b) in enumerate(zip(counters[0], counters[-1], strict=True)):
        if sum(group[k] for group in totals.values()) != b-a:
            raise ValueError("onset xrun partition disagrees with driver totals")
    return totals


def summarize(runs, origin, ticks, nodes):
    """Count runs, never missing frames or the sum of shared xrun increments."""
    if len(ticks) < 2 or not nodes or len(set(nodes)) != len(nodes):
        raise ValueError("missing driver observations or invalid nodes")
    times = []
    starts = []
    counters = []
    previous = None
    for tick in ticks:
        stamp = tick["stamp"]
        sequence = tick["sequence"]
        counts = tuple(tick["inputs"].get(node) for node in nodes)
        if (any(type(v) is not int or v < 0 for v in counts)
                or previous and (stamp < previous[0] or sequence <= previous[1]
                                 or any(a < b for a, b in zip(counts, previous[2])))):
            raise ValueError("incomplete or regressing driver observations")
        previous = stamp, sequence, counts
        # Match the same rounded 48 kHz timestamps as the packet profiler.
        position = frame(stamp)
        if not times or times[-1] != position:
            starts.append(len(counters))
            times.append(position)
        counters.append(counts)
    starts.append(len(counters))

    def edge(i, *, detail=False):
        if not 0 <= i < len(times)-1:
            return "outside"
        first, middle, stop = starts[i:i+3]
        # Include both repeated runs when checking for unobserved sequences.
        if ticks[stop-1]["sequence"]-ticks[first]["sequence"]+1 != stop-first:
            return "skipped"
        bounds = counters[first], counters[middle-1], counters[middle], counters[stop-1]
        if detail:
            return "/".join(("L"*(b > a) + "C"*(c > b) + "R"*(d > c)) or "-"
                            for a, b, c, d in zip(*bounds, strict=True))
        return "".join("R" if c > b else "P" if d > a else "F"
                       for a, b, c, d in zip(*bounds, strict=True))

    results = {k: Counter() for k in ("previous", "current", "next")}
    regions = Counter()
    used = set()
    boundaries = repeated = changed = 0
    last = -1
    for start, end in runs:
        if not last < start < end:
            raise ValueError("invalid or unmerged mixer runs")
        last = end
        if origin is None:
            for totals in results.values():
                totals["unanchored"] += 1
            regions["unanchored"] += 1
            continue
        point = origin+start
        # An exact boundary belongs to the interval starting at that frame.
        i = bisect_right(times, point)-1
        label = edge(i, detail=True)
        regions[label] += 1
        if label not in ("outside", "skipped"):
            used.add(i)
        for delta, totals in zip((-1, 0, 1), results.values()):
            totals[edge(i+delta) if 0 <= i < len(times)-1 else "outside"] += 1
        if 0 <= i < len(times)-1:
            boundaries += point == times[i]
            repeated += starts[i+2]-starts[i] > 2
            changed += any(edge(bisect_right(times, p)-1) != edge(i) for p in (point-1, point+1))
    return dict(runs=len(runs), boundary=boundaries, repeated=repeated, sensitive=changed,
                regions=dict(regions), intervals=len(used), deltas=_deltas(counters, starts, used),
                **{k: dict(v) for k, v in results.items()})
