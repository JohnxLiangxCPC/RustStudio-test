"""Match missing mixer starts to nearby intact audio without reusing worker samples."""
from bisect import bisect_left, bisect_right
from collections import Counter

from lite_paired_schedule import wait_pair


def _stamp(position):
    # The mix anchor was rounded to the nearest 48 kHz sample. Enclose
    # both possible half-frame limits, including fractional nanoseconds.
    return ((2*position-1)*10**9//96000, ((2*position+1)*10**9+95999)//96000)


def _window(start, origin, timeline, load, period, frames):
    if start < period or start+2*period > frames:
        return None
    edges = [_stamp(origin+start+k*period) for k in (-1, 0, 1, 2)]
    rows = timeline.rows
    first = bisect_right(rows, edges[0][0], key=lambda row: row[1])-1
    last = bisect_left(rows, edges[-1][1], key=lambda row: row[0])
    if first < 0 or last >= len(rows) or rows[first][0] < load[0] or rows[last][1] > load[1]:
        return None
    return edges, range(first, last+1)


def _labels(edges, timeline, period):
    # Score the full span separately. Adjacent bounds can straddle the
    # same counter change, so adding their waits would double count it.
    pairs = {}
    for key, i, j in (("before", 0, 1), ("start", 1, 2), ("after", 2, 3), ("whole", 0, 3)):
        bounds = timeline.bounds(*edges[i], *edges[j])
        pairs[key] = wait_pair(bounds, period).split("_")
    return pairs


def compare(runs, origin, timeline, load, period, frames):
    """Use equal-duration windows on the same sample grid, at most 250 ms away."""
    if period < 2 or frames <= 0 or load[0] >= load[1]:
        raise ValueError("invalid matched wait window")
    last = -1
    for start, end in runs:
        if not last < start < end <= frames:
            raise ValueError("invalid matched loss intervals")
        last = end

    omitted = Counter()
    selection = {}
    rank = {"short": 0, "unknown": 1, "long": 2}

    def account(reason, length, labels=None):
        # Frame counts cover the entire missing run. Wait labels cover
        # only its three-period onset window, never its complete length.
        group = selection.setdefault(reason, dict(runs=0, frames=0))
        group["runs"] += 1
        group["frames"] += length
        if labels is not None:
            for name, label in zip(("server", "capture"), labels["whole"], strict=True):
                group.setdefault(name, [0, 0, 0])[rank[label]] += 1

    reserved = set()
    cases = []
    for i, (start, end) in enumerate(runs):
        if origin is None:
            account("unanchored", end-start)
            omitted["unanchored"] += 1
            continue
        window = _window(start, origin, timeline, load, period, frames)
        if window is None:
            reason = "outside"
        elif ((i and runs[i-1][1] > start-period)
              or (i+1 < len(runs) and runs[i+1][0] < start+2*period)):
            reason = "cluster"
        elif not reserved.isdisjoint(window[1]):
            reason = "shared"
        else:
            reserved.update(window[1])
            cases.append((start, end-start, window[0]))
            continue
        omitted[reason] += 1
        account(reason, end-start)

    # Both orders start from exactly the same reserved onset reads.
    # Do not pool the two passes as independent observations.
    forward = _allocate(cases, runs, reserved, origin, timeline, load, period, frames)
    reverse = _allocate(reversed(cases), runs, reserved, origin, timeline, load, period, frames)
    earlier = later = farthest = 0
    counts = {name: {} for name in ("server", "capture")}
    order = {}
    for start, length, edges in cases:
        reason, point, intact = forward[start]
        _, back, alternate = reverse[start]
        loss = _labels(edges, timeline, period)
        account(reason, length, loss)
        if point is None:
            key = "neither" if back is None else "reverse_only"
        elif back is None:
            key = "forward_only"
        else:
            key = "same" if back == point else "changed"
        group = order.setdefault(key, dict(runs=0, frames=0))
        group["runs"] += 1
        group["frames"] += length
        for direction, labels in (("forward", intact), ("reverse", alternate)):
            if labels is None:
                continue
            side = group.setdefault(direction, {})
            for i, worker in enumerate(counts):
                cell = 3*rank[loss["whole"][i]]+rank[labels["whole"][i]]
                side.setdefault(worker, [0]*9)[cell] += 1

        if point is None:
            omitted["unmatched"] += 1
            continue
        earlier += point < start
        later += point > start
        farthest = max(farthest, abs(point-start))
        for k, worker in enumerate(counts.values()):
            for phase in loss:
                cell = 3*rank[loss[phase][k]]+rank[intact[phase][k]]
                worker.setdefault(phase, [0]*9)[cell] += 1

    return dict(pairs=earlier+later, earlier=earlier, later=later, farthest_frames=farthest,
                omitted=dict(omitted), counts=counts, selection=selection, order=order)


def _allocate(cases, runs, reserved, origin, timeline, load, period, frames):
    used_controls = set()

    def control(start):
        # Report the furthest selection step reached by any candidate.
        reason = "no_intact"
        for step in range(3, 12000//period+1):
            for sign in ((-1, 1) if earlier <= later else (1, -1)):
                point = start+sign*step*period
                # A gap ending exactly at the left edge is outside.
                i = bisect_right(runs, point-period, key=lambda run: run[1])
                if i < len(runs) and runs[i][0] < point+2*period:
                    continue
                other = _window(point, origin, timeline, load, period, frames)
                if other is None:
                    continue
                if not reserved.isdisjoint(other[1]):
                    if reason == "no_intact":
                        reason = "case_overlap"
                elif not used_controls.isdisjoint(other[1]):
                    reason = "control_overlap"
                else:
                    return "paired", (point, other)
        return reason, None

    earlier = later = 0
    result = {}
    for start, _, _ in cases:
        reason, match = control(start)
        if match is None:
            result[start] = (reason, None, None)
            continue
        point, (reference, indexes) = match
        used_controls.update(indexes)
        earlier += point < start
        later += point > start
        result[start] = (reason, point, _labels(reference, timeline, period))
    return result
