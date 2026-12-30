"""Place the previous dispatch against the first missed PipeWire cycle."""
from collections import Counter

from pipewire_cycles import ticks as frame


def classify(row, ticks):
    """Keep scheduler counters and wall-clock brackets independent."""
    left, right = row["ticks"]
    packet = row["packet"]
    prior = row["prior_frames"]
    start, stop = packet["dispatch_ns"]
    if (start[1]-start[0] != stop[1]-stop[0] or start[0] > start[1]
            or start[0] > stop[0] or prior <= 0 or row["frames"] <= 0):
        raise ValueError("invalid steady dispatch bounds")
    a, b = ticks[left]["stamp"], ticks[right]["stamp"]
    first = ticks[left+1]["stamp"]
    aligned = (right > left+1 and frame(first)-frame(a) == prior
               and frame(b)-frame(first) == row["frames"])
    # Only an observed tick exactly at the previous packet end can serve
    # as the first missing cycle. Never estimate it from the sample rate.
    offset = [v + (b-first) for v in start] if aligned else None
    position = ("unaligned" if offset is None else "before" if offset[1] < 0 else
                "reached" if offset[0] >= 0 else "uncertain")
    duration = prior * 1_000_000_000
    sample = packet["worker"]
    wait = ("unknown" if sample is None else
            "long" if sample["wait_ns"]*48000 >= duration else "short")
    # A follower may retain the same wake across several snapshots. Only
    # report a wake if every possible containing snapshot agrees.
    candidate = {item["wake_ns"] for item, state in zip(row["signals"], row["bracket"], strict=True)
                 if state == "inside"}
    wake = next(iter(candidate)) if len(candidate) == 1 and "uncertain" not in row["bracket"] else None
    return dict(wait=wait, prior=position, prior_from_first_ns=offset, return_dispatch_ns=stop,
                dispatch_span_ns=stop[0]-start[0], wake_ns=wake,
                wake_to_dispatch_ns=[v-wake for v in stop] if wake is not None else None)


def dispatch_rises(rows, ticks):
    """Count packet gaps with an observed rise, never sum shared xrun deltas."""
    counts = Counter()
    for row in rows:
        if row["scope"] != "matched" or not row["xruns"]:
            continue
        edge = row["dispatch"] = classify(row, ticks)
        counts[edge["wait"]+"_"+edge["prior"]] += 1
    return dict(counts)
