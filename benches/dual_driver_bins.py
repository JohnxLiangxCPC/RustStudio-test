"""Compare observed xrun changes, runnable waits and mixer loss in 40 adjacent 50 ms intervals."""
from itertools import pairwise

from probe_schedule import NS, RATE

WIDTH = RATE // 20
COUNT = 40


def mask(values):
    return "".join("?" if v is None else "+" if v else "-" for v in values)


def slot(stamp, origin):
    # Preserve fractional frame boundaries. The mixer epoch is already in frames.
    return (stamp * RATE - origin * NS) // (WIDTH * NS)


def waits(samples, origin):
    """Threshold is the shorter driver period. Never split scheduler counter changes."""
    groups = [[] for _ in range(COUNT)]
    for a, b, counters in samples:
        i = slot(a, origin)
        if 0 <= i < COUNT and slot(b, origin) == i:
            groups[i].append((a, b, counters[1]))
    result = []
    for group in groups:
        if len(group) < 2 or group[-1][0] - group[0][1] < 35_000_000:
            result.append(None)
        else:
            delta = group[-1][2] - group[0][2]
            if delta < 0:
                raise ValueError("worker wait reset")
            result.append(delta * RATE >= 256 * NS)
    return mask(result)


def timeline(ticks, names, origin, first, spans, expected):
    """Use later scheduled observations, including repeated stamps. Keep unknown edges."""
    increments = [[0] * COUNT for _ in names]
    unknown = {0, COUNT - 1}
    for a, b in pairwise(ticks):
        lo, hi = slot(a["stamp"], origin), slot(b["stamp"], origin)
        if not 0 <= lo <= hi < COUNT or b["sequence"] <= a["sequence"]:
            raise ValueError("invalid driver observation order")
        if b["sequence"] != a["sequence"] + 1 or hi > lo + 1:
            unknown.update(range(lo, hi + 1))
        for name, track in zip(names, increments, strict=True):
            delta = b["inputs"][name] - a["inputs"][name]
            if delta < 0:
                raise ValueError("xrun reset")
            track[hi] += delta
    # A delayed first or early final observation cannot prove a quiet edge.
    unknown.update(range(slot(ticks[0]["stamp"], origin) + 1))
    unknown.update(range(slot(ticks[-1]["stamp"], origin), COUNT))
    missing = []
    for i in range(COUNT):
        start = first * RATE + i * WIDTH
        missing.append(sum(max(0, min(start + WIDTH, s["start"] + s["frames"]) - max(start, s["start"]))
                           for s in spans))
    if sum(missing) != expected:
        raise ValueError("50 ms totals disagree with mixer seconds")

    def changes(tracks):
        return mask(None if i in unknown else any(t[i] for t in tracks) for i in range(COUNT))

    return dict(missing=mask(missing), capture=changes(increments[:1]), upstream=changes(increments[1:]))
