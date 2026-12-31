"""Relate repeated profiler clocks to recorder boundaries without repairing the timeline."""
from collections import Counter

from pipewire_cycles import ticks

WINDOW_LIMIT = 64
STEP_LIMIT = 12


def _step(a, b):
    def delta(key):
        x, y = a.get(key), b.get(key)
        if all(type(v) is int and 0 <= v < 2**64 for v in (x, y)):
            return y - x

    return dict(clock=ticks(b["nsec"])-ticks(a["nsec"]), elapsed_ns=delta("nsec"), position=delta("position"),
                cycle=delta("cycle"), duration=a.get("duration"))


def repeat_details(records, lower, upper, indices, rows, names, pairs, packets):
    """Use the same bracketing indices as the validated, unsorted xrun counters."""
    clocks = [r for r in records if r.get("type") == "clock" and lower <= r["nsec"] <= upper]
    if len(clocks) != len(rows) or any(c["nsec"] != r[0] for c, r in zip(clocks, rows)):
        raise ValueError("inconsistent repeat timeline")
    counts = Counter(ticks(c["nsec"]) for c in clocks)
    result = []
    for left, right in indices:
        a, b = ticks(rows[left][0]), ticks(rows[right][0])
        unique = ticks(lower) < a < b < ticks(upper) and counts[a] == counts[b] == 1
        stop = min(right, left+STEP_LIMIT)
        steps = [_step(clocks[i], clocks[i+1]) for i in range(left, stop)]
        window = dict(edges=right-left, span=b-a, steps=steps, omitted=right-stop,
                      offset_ns=rows[left][0]-lower, span_ns=rows[right][0]-rows[left][0],
                      position=_step(clocks[left], clocks[right])["position"],
                      unique=unique, xruns={}, exact={}, partial={})
        for name, node in names.items():
            window["xruns"][name] = rows[right][3][node][1] - rows[left][3][node][1]
            gaps = packets[name]["gaps"]
            if len(gaps) != len(pairs[name]):
                raise ValueError("incomplete gap list")
            matches = [i for i, (x, y) in enumerate(pairs[name]) if x < b and a < y and x < y]
            window["partial"][name] = matches
            index = None
            if unique and len(matches) == 1:
                k, = matches
                gap = gaps[k]
                if (pairs[name][k] == (a, b) and b-a == gap["driver_step"]
                        and b-a == gap["prior_frames"] + gap["frames"] and gap["prior_frames"] > 0
                        and window["position"] == b-a):
                    index = k
                    window["partial"][name] = []
            window["exact"][name] = index
        result.append(window)
    return result
