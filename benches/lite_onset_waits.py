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
    reserved = set()
    cases = []
    for i, (start, _) in enumerate(runs):
        if origin is None:
            omitted["unanchored"] += 1
            continue
        window = _window(start, origin, timeline, load, period, frames)
        if window is None:
            omitted["outside"] += 1
        elif ((i and runs[i-1][1] > start-period)
              or (i+1 < len(runs) and runs[i+1][0] < start+2*period)):
            omitted["cluster"] += 1
        elif not reserved.isdisjoint(window[1]):
            omitted["shared"] += 1
        else:
            reserved.update(window[1])
            cases.append((start, window[0]))

    def control(start):
        for step in range(3, 12000//period+1):
            for sign in ((-1, 1) if earlier <= later else (1, -1)):
                point = start+sign*step*period
                # A gap ending exactly at the left edge is outside.
                i = bisect_right(runs, point-period, key=lambda run: run[1])
                if i < len(runs) and runs[i][0] < point+2*period:
                    continue
                other = _window(point, origin, timeline, load, period, frames)
                if other is not None and reserved.isdisjoint(other[1]):
                    return point, other
        return None

    earlier = later = farthest = 0
    # Rows represent the loss window, columns its matched intact window.
    rank = {"short": 0, "unknown": 1, "long": 2}
    counts = {name: {} for name in ("server", "capture")}
    for start, edges in cases:
        match = control(start)
        if match is None:
            omitted["unmatched"] += 1
            continue
        point, (reference, indexes) = match
        reserved.update(indexes)
        earlier += point < start
        later += point > start
        farthest = max(farthest, abs(point-start))
        loss = _labels(edges, timeline, period)
        intact = _labels(reference, timeline, period)
        for k, worker in enumerate(counts.values()):
            for phase in loss:
                cell = 3*rank[loss[phase][k]]+rank[intact[phase][k]]
                worker.setdefault(phase, [0]*9)[cell] += 1

    return dict(pairs=earlier+later, earlier=earlier, later=later, farthest_frames=farthest,
                omitted=dict(omitted), counts=counts)
