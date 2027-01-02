"""Compare complete sequences of playback counter rises without splitting neighboring rises."""
from collections import Counter
from itertools import groupby

from fixture_cadence import PACKET
from fixture_load import contrast
from lite_paired_schedule import wait_pair
from pipewire_cycles import ticks


def measure(timeline, inner, left, right):
    a, b = inner[left][0], inner[right][0]
    bounds = timeline.bounds(a, a, b, b)
    return dict(pair=wait_pair(bounds, (right-left)*PACKET), **{
        key: [bounds[s][key][1] if bounds[s] else None for s in ("inner", "outer")]
        for key in ("server", "capture")})


def runs(worker, inner, timeline):
    """Keep all rise sequences. Compare only equal-length, unique and unbroken periods."""
    events = worker["playback"]["events"]
    stamps = [ticks(s[0]) for s in inner]
    frequency = Counter(stamps)
    changes = {e["index"] for e in events}
    if len(changes) != len(events) or [e["index"] for e in events] != sorted(changes):
        raise ValueError("duplicate or unordered playback rises")
    rows = []
    for _, group in groupby(enumerate(events), key=lambda pair: pair[1]["index"]-pair[0]):
        batch = [e for _, e in group]
        i, size = batch[0]["index"], len(batch)
        if i < 1 or i+size > len(inner):
            raise ValueError("invalid playback sequence")
        left, right = i-1, i+size-1
        start, end = left-size, right+size
        row = dict(index=i, observations=size, increases=sum(e["delta"]["playback"] for e in batch),
                   kinds=[e["kind"] for e in batch])
        rows.append(row)

        def regular(a, b):
            return all(frequency[stamps[j]] == 1 and stamps[j]-stamps[left] == (j-left)*PACKET
                       for j in range(a, b+1))

        if not regular(left, right):
            row["status"] = "irregular"
            continue
        row["center"] = measure(timeline, inner, left, right)
        if start < 0 or end >= len(inner):
            row["status"] = "boundary"
        elif not regular(start, end):
            row["status"] = "irregular_control"
        elif any(j in changes for j in (*range(start+1, left+1), *range(right+1, end+1))):
            row["status"] = "other_rise"
        else:
            row["status"] = "matched"
            row["before"] = measure(timeline, inner, start, left)
            row["after"] = measure(timeline, inner, right, end)
            row["change"] = {k: contrast(row["center"][k], row["before"][k], row["after"][k])
                             for k in ("server", "capture")}
    if sum(r["increases"] for r in rows) != worker["xruns"]["playback"]:
        raise ValueError("incomplete playback sequence inventory")
    return rows
