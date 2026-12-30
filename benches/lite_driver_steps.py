"""Describe driver clock steps without inferring missing packet clocks."""
from collections import Counter

from lite_steady_load import windows
from lite_steady_phases import classify
from pipewire_cycles import ticks as frame
from worker_trace_pair import NODES


def summarize(ticks, node, source, clocks, by_frame, bounds):
    """Keep signed frame errors for consecutive observations only.

    A discontinuity can occur between packets or just after recovery. The
    latter still excludes the gap from strict callback matching. Don't
    double-count a step reused by neighbouring returns.
    """
    if len(ticks) < 2:
        raise ValueError("missing driver observations")
    phases = windows(bounds)
    labels = Counter()
    affected = Counter()
    covers = Counter()
    follows = Counter()
    for row, (before, end, length) in zip(source["rows"], clocks, strict=True):
        label = row["scope"]
        if int(length) != row["frames"]:
            raise ValueError("driver gap length changed")
        if label == "matched":
            continue
        labels[label] += 1
        affected[label] += row["frames"]
        if label not in ("irregular", "skipped"):
            continue
        a, = by_frame[int(before)]
        b, = by_frame[int(end)]
        if not 0 <= a < b < len(ticks)-1:
            raise ValueError("invalid discontinuity window")
        covers.update(range(a, b))
        follows[b] += 1

    keys = {NODES[1]: (node, "tone-mic"),
            NODES[0]: (node, "pw-play", "test-output")}[node]
    totals = Counter()
    rises = Counter()
    examples = []
    for i, (left, right) in enumerate(zip(ticks, ticks[1:])):
        count = right["sequence"] - left["sequence"]
        elapsed = frame(right["stamp"]) - frame(left["stamp"])
        expected = left["duration"]
        if count <= 0 or elapsed < 0 or expected <= 0:
            raise ValueError("invalid driver step")
        error = elapsed - expected if count == 1 else None
        if error == 0:
            continue
        kind = ("skipped" if error is None else "repeated" if elapsed == 0
                else "early" if error < 0 else "late")
        location = ("shared" if covers[i]+follows[i] > 1 else "during" if covers[i]
                    else "following" if follows[i] else "other")
        phase = classify(phases, left["stamp"], right["stamp"])
        delta = [right["inputs"][k]-left["inputs"][k] for k in keys]
        if min(delta) < 0:
            raise ValueError("driver counter reset")
        totals[kind] += 1
        totals[location] += 1
        rises.update(dict(zip(keys, delta, strict=True)))
        examples.append(dict(phase=phase, at=location, skip=count-1, expected=expected,
                             actual=elapsed, error=error, xruns=delta))
    # Prefer the packet evidence in the bounded view, but retain all counts.
    examples.sort(key=lambda item: (item["at"] == "other", not any(item["xruns"])))
    return dict(gaps=dict(labels), raw_frames=dict(affected), counts=dict(totals),
                xruns=dict(rises), examples=examples[:8], omitted=max(0, len(examples)-8))
