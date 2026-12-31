"""Partition submitted missing input frames by paired PipeWire observations."""
from collections import Counter

from lite_paired_schedule import wait_pair


def upstream_signals(row, ticks, upstream, times):
    """Read each node over exactly the same candidate endpoints as capture."""
    if row["scope"] == "matched":
        a, b = row["ticks"]
        indices = a, a, b, b
    else:
        indices = row["candidate_ticks"]
    i, j, k, l = indices
    if not (0 <= i <= j < k <= l < len(ticks)
            and tuple(ticks[x]["stamp"] for x in indices) == times):
        raise ValueError("upstream endpoints disagree with the packet clock")
    result = []
    for node in upstream:
        values = [ticks[x]["inputs"].get(node) for x in indices]
        if any(type(v) is not int or v < 0 for v in values) or values != sorted(values):
            raise ValueError("missing or decreasing upstream xrun counter")
        # Monotone counters ensure all endpoint choices lie within these limits.
        a, b, c, d = values
        result.append("rise" if c > b else "possible" if d > a else "flat")
    return result


def capture_totals(paths):
    """Keep the original per-capture keys available to earlier comparisons."""
    result = Counter()
    for key, frames in paths.items():
        result[key.split(":", 1)[0]] += frames
    return dict(result)


def evidence(row, ticks, timeline, window, interval, period, upstream):
    """Use the packet endpoints only. The following cycle is a separate observation."""
    if row["scope"] == "matched":
        i, j = row["ticks"]
        start = latest = ticks[i]["stamp"]
        earliest = end = ticks[j]["stamp"]
        low = high = row["xruns"]
    elif (clock := row.get("driver_clock")) is not None:
        a, b = window
        start, end = clock["relative_ns"]
        latest, earliest = clock["core_ns"]
        start, latest, earliest, end = a+start, a+latest, b+earliest, b+end
        low, high = clock["xruns"]
    else:
        return "unobserved"
    if not 0 <= low <= high:
        raise ValueError("invalid capture xrun bounds")
    bounds = timeline.bounds(start, latest, earliest, end)
    signal = "rise" if low else "possible" if high else "flat"
    phase = "load" if interval[0] <= start and end <= interval[1] else "other"
    label = "_".join((phase, signal, wait_pair(bounds, period)))
    if upstream:
        signals = upstream_signals(row, ticks, upstream, (start, latest, earliest, end))
        return ":".join([label, *signals])
    return label


def partition(source, runs, submitted, ticks, timeline, window, interval, period, *, upstream=()):
    """Intersect half-open mixer runs with every gap, including the private tail."""
    tail = source.get("tone_tail", {})
    extra = tail.get("rows", [])
    omitted = tail.get("omitted", source["omitted"])
    if omitted < 0 or len(extra)+omitted != source["omitted"]:
        raise ValueError("inconsistent paired gap tail")
    if runs is None or sum(b-a for a, b in runs) != submitted:
        raise ValueError("missing or inconsistent submitted mixer ranges")
    # An unseen gap can overlap any apparently unique owner, even a prior one.
    if omitted:
        return {"incomplete": submitted} if submitted else {}

    rows = source["rows"]+extra
    events = []
    for i, row in enumerate(rows):
        a = row["start"]
        events.extend(((a, 1, i), (a+row["frames"], -1, i)))
    for a, b in runs:
        events.extend(((a, 1, None), (b, -1, None)))

    result = Counter()
    active = set()
    labels = {}
    missing = False
    previous = None
    for pos, delta, index in sorted(events, key=lambda event: event[:2]):
        if missing and pos > previous:
            if not active:
                key = "outside"
            elif len(active) > 1:
                key = "multiple"
            else:
                owner, = active
                if owner not in labels:
                    labels[owner] = evidence(rows[owner], ticks, timeline, window, interval, period, upstream)
                key = labels[owner]
            result[key] += pos-previous
        if index is None:
            if missing == (delta > 0):
                raise ValueError("overlapping or invalid mixer ranges")
            missing = delta > 0
        elif delta > 0:
            active.add(index)
        else:
            active.remove(index)
        previous = pos
    if sum(result.values()) != submitted:
        raise ValueError("paired loss differs from submitted frames")
    return dict(result)
