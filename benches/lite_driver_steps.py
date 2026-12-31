"""Describe driver clock steps without inferring missing packet clocks."""
from collections import Counter

from lite_steady_load import windows
from lite_steady_phases import classify
from pipewire_cycles import ticks as frame
from worker_trace_pair import NODES


def candidate_bounds(ticks, keys, starts, ends):
    """Bracket counter changes between packets. Never choose a repeated tick.

    With monotone timestamps and counters the latest start and earliest end
    give the minimum, and the opposite endpoints give the maximum. This
    includes every pair without materializing their Cartesian product.
    """
    if (not starts or not ends or len(starts)*len(ends) < 2
            or not 0 <= starts[0] <= starts[-1] < ends[0] <= ends[-1] < len(ticks)):
        raise ValueError("invalid repeated driver endpoints")
    lower = ticks[starts[-1]], ticks[ends[0]]
    upper = ticks[starts[0]], ticks[ends[-1]]
    changes = {}
    for key in keys:
        low, high = (b["inputs"][key]-a["inputs"][key] for a, b in (lower, upper))
        if not 0 <= low <= high:
            raise ValueError("inconsistent xrun bounds")
        changes[key] = [low, high]
    skipped = [ticks[j]["sequence"]-ticks[i]["sequence"]-(j-i)
               for i, j in ((starts[-1], ends[0]), (starts[0], ends[-1]))]
    return dict(endpoints=[len(starts), len(ends)], skipped=skipped, xruns=changes)


def discontinuity(ticks, node, starts, ends):
    """Split the guaranteed interval from changes at repeated endpoints.

    The extra observation after a unique return is only a guard used by
    scope(). Its counter must not enter the range between the packets.
    """
    a, b = starts[-1], ends[0]
    if not 0 <= starts[0] <= a < b <= ends[-1] < len(ticks):
        raise ValueError("invalid driver interval")
    repeated = len(starts) > 1 or len(ends) > 1
    steps = Counter()
    changes = Counter()

    def edge(i):
        left, right = ticks[i], ticks[i+1]
        count = right["sequence"] - left["sequence"]
        delta = right["inputs"][node] - left["inputs"][node]
        elapsed = frame(right["stamp"]) - frame(left["stamp"])
        duration = left["duration"]
        if count < 1 or delta < 0 or elapsed < 0 or duration <= 0:
            raise ValueError("invalid discontinuous driver step")
        kind = ("skipped" if count > 1 else "repeat" if elapsed == 0 else
                "early" if elapsed < duration else "late" if elapsed > duration else "regular")
        return kind, delta

    for i in range(a, b):
        kind, delta = edge(i)
        steps[kind] += 1
        changes[kind] += delta
    low = sum(changes.values())
    # A counter rise in one of the repeated endpoint runs is possible
    # evidence only, even if every candidate has a different sequence.
    extra = sum(edge(i)[1] for i in range(starts[0], a))
    extra += sum(edge(i)[1] for i in range(b, ends[-1]))
    following = edge(b) if len(ends) == 1 and b+1 < len(ticks) else None
    inside = any(k != "regular" for k in steps)
    after = following is not None and following[0] != "regular"
    if not repeated and not (inside or after):
        raise ValueError("missing driver discontinuity")
    location = ("ambiguous" if repeated else "both" if inside and after else
                "between" if inside else "following")
    return dict(location=location, xruns=[low, low+extra], steps=dict(steps),
                changes=dict(changes), following=following)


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
    keys = {NODES[1]: (node, "tone-mic"),
            NODES[0]: (node, "pw-play", "test-output")}[node]
    ambiguous = []
    possibilities = Counter()
    for row, (before, end, length) in zip(source["rows"], clocks, strict=True):
        label = row["scope"]
        if int(length) != row["frames"]:
            raise ValueError("driver gap length changed")
        if label == "matched":
            continue
        labels[label] += 1
        affected[label] += row["frames"]
        if label == "ambiguous":
            limits = candidate_bounds(ticks, keys, by_frame[int(before)], by_frame[int(end)])
            low, high = limits["xruns"][node]
            possibilities["all" if low else "some" if high else "none"] += 1
            ambiguous.append(dict(index=row["index"], **limits))
        if label not in ("irregular", "skipped"):
            continue
        a, = by_frame[int(before)]
        b, = by_frame[int(end)]
        if not 0 <= a < b < len(ticks)-1:
            raise ValueError("invalid discontinuity window")
        covers.update(range(a, b))
        follows[b] += 1

    totals = Counter()
    rises = Counter()
    examples = []
    for i, (left, right) in enumerate(zip(ticks, ticks[1:])):
        count = right["sequence"] - left["sequence"]
        elapsed = frame(right["stamp"]) - frame(left["stamp"])
        expected = left["duration"]
        if count <= 0 or elapsed < 0 or expected <= 0:
            raise ValueError("invalid driver step")
        delta = [right["inputs"][k]-left["inputs"][k] for k in keys]
        if min(delta) < 0:
            raise ValueError("driver counter reset")
        error = elapsed - expected if count == 1 else None
        if error == 0:
            continue
        kind = ("skipped" if error is None else "repeated" if elapsed == 0
                else "early" if error < 0 else "late")
        location = ("shared" if covers[i]+follows[i] > 1 else "during" if covers[i]
                    else "following" if follows[i] else "other")
        phase = classify(phases, left["stamp"], right["stamp"])
        totals[kind] += 1
        totals[location] += 1
        rises.update(dict(zip(keys, delta, strict=True)))
        examples.append(dict(phase=phase, at=location, skip=count-1, expected=expected,
                             actual=elapsed, error=error, xruns=delta))
    # Prefer the packet evidence in the bounded view, but retain all counts.
    examples.sort(key=lambda item: (item["at"] == "other", not any(item["xruns"])))
    return dict(gaps=dict(labels), raw_frames=dict(affected), counts=dict(totals),
                ambiguous=dict(capture=dict(possibilities), examples=ambiguous[:4],
                               omitted=max(0, len(ambiguous)-4)),
                xruns=dict(rises), examples=examples[:8], omitted=max(0, len(examples)-8))
