"""Relate repeated profiler clocks to recorder boundaries without repairing the timeline."""
from bisect import bisect_left, bisect_right
from collections import Counter

from pipewire_cycles import ticks

WINDOW_LIMIT = 64
STEP_LIMIT = 12


def gap_brackets(rows, lower, upper, names, pairs, bounds):
    """Bound each gap with the nearest strictly outside unique 48 kHz readings."""
    # Caller has validated original order, node IDs and both monotone counters.
    stamps = [ticks(r[0]) for r in rows]
    counts = Counter(stamps)
    left, right = ticks(lower), ticks(upper)
    unique = [t for t in stamps if left < t < right and counts[t] == 1]

    def bracket(node, start, stop, bound):
        if bound is None:
            return None
        i, j = bisect_left(unique, start), bisect_right(unique, stop)
        if not i or j == len(unique):
            return None
        before, after = unique[i-1], unique[j]
        a, b = bisect_left(stamps, start), bisect_right(stamps, start)-1
        c, d = bisect_left(stamps, stop), bisect_right(stamps, stop)-1
        if not left < start < stop < right or not a <= b < c <= d:
            raise ValueError("missing gap endpoint observations")

        def counter(index):
            return rows[index][3][node][1]

        if bound != dict(minimum=counter(c)-counter(b), maximum=counter(d)-counter(a),
                         observations=[b-a+1, d-c+1]):
            raise ValueError("gap bracket disagrees with endpoint bounds")
        lo, hi = bisect_left(stamps, before), bisect_left(stamps, after)
        # The two endpoint spreads cannot be assigned to individual cycles.
        # Keep the intervals disjoint. Overlapping brackets must not be summed.
        return dict(before_ticks=start-before, after_ticks=after-stop,
                    before=counter(a)-counter(lo), start_spread=counter(b)-counter(a),
                    inside=counter(c)-counter(b), stop_spread=counter(d)-counter(c),
                    after=counter(hi)-counter(d), total=counter(hi)-counter(lo))

    return {name: [bracket(node, start, stop, bound)
                   for (start, stop), bound in zip(pairs[name], bounds[name], strict=True)]
            for name, node in names.items()}


def _step(a, b):
    def delta(key):
        x, y = a.get(key), b.get(key)
        if all(type(v) is int and 0 <= v < 2**64 for v in (x, y)):
            return y - x

    return dict(clock=ticks(b["nsec"])-ticks(a["nsec"]), elapsed_ns=delta("nsec"), position=delta("position"),
                cycle=delta("cycle"), duration=a.get("duration"))


def regular_steps(clocks, rows, counts, lower, upper, first, last, period):
    """Require unique observation times and continuous driver cycles."""
    if first < 0 or last >= len(rows):
        return False
    start, stop = rows[first][0], rows[last][0]
    a, b = ticks(start), ticks(stop)
    if not ticks(lower) < a < b < ticks(upper):
        return False
    for i in range(first, last+1):
        if counts[ticks(rows[i][0])] != 1 or clocks[i].get("duration") != period:
            return False
        if i != first:
            step = _step(clocks[i-1], clocks[i])
            if (step["clock"], step["position"], step["cycle"]) != (period, period, 1):
                return False
    return True


def adjacent(clocks, rows, counts, names, pairs, lower, upper, first, last, period):
    """Require ordinary driver steps and flat input counters at both ends."""
    if not regular_steps(clocks, rows, counts, lower, upper, first, last, period):
        return None
    start, stop = rows[first][0], rows[last][0]
    a, b = ticks(start), ticks(stop)
    for name, node in names.items():
        if rows[first][3][node] != rows[last][3][node]:
            return None
        # The gap itself shares a boundary with this control. Exclude
        # overlap with a gap on either input, including a clock reversal.
        if any(x >= y or (x < b and a < y) for x, y in pairs[name]):
            return None
    return dict(offset_ns=start-lower, span_ns=stop-start, periods=last-first)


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
        period = steps[0]["duration"]
        if (all(index is not None for index in window["exact"].values())
                and type(period) is int and period > 0 and (b-a) % period == 0
                and 0 < (b-a)//period <= STEP_LIMIT and not window["omitted"]
                and all(step["duration"] == period for step in steps)
                and all(packets[n]["gaps"][i]["prior_frames"] == period
                        for n, i in window["exact"].items())):
            length = (b-a)//period
            window["adjacent"] = {
                label: adjacent(clocks, rows, counts, names, pairs, lower, upper, i, i+length, period)
                for label, i in (("before", left-length), ("after", right))}
        result.append(window)
    return result
