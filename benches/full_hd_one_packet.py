"""Compare isolated, decoded one-packet losses with nearby regular PipeWire cycles."""
from collections import Counter

from full_hd_empty_schedule import bounds, compare
from full_hd_schedule import interval
from pipewire_cycles import ticks
from recording_xruns import gap_history
from repeat_clocks import adjacent, regular_steps
from worker_trace_pair import NODES, _counter_rows

NAMES = dict(zip(("system", "microphone"), NODES, strict=True))


def one_packet(report, records, timeline, lower, upper, text):
    """Preserve all decoded candidates, including unmatched or ambiguous observations."""
    tracks = report.get("cycles") or report["packets"]
    pairs = {n: [(int(x), int(y)) for x, y in gap_history(text, n)[0]] for n in NAMES}
    for name in NAMES:
        if len(pairs[name]) != len(tracks[name]["gaps"]):
            raise ValueError("missing packet clock edges")
    rows = _counter_rows(records, lower, upper, allow_equal=True)
    clocks = [r for r in records if r.get("type") == "clock" and lower <= r["nsec"] <= upper]
    counts = Counter(ticks(r[0]) for r in rows)
    index = {ticks(r[0]): i for i, r in enumerate(rows)}

    def delta(i, j):
        return {n: rows[j][3][node][1]-rows[i][3][node][1] for n, node in NAMES.items()}

    def regular(i, j, period):
        return regular_steps(clocks, rows, counts, lower, upper, i, j, period)

    def sample(i, period):
        return bounds(interval(timeline, lower, upper, rows[i][0], rows[i+2][0], period), period)

    results = []
    for loss in report["aac_losses"]:
        if any(len(loss["inputs"].get(n, [])) != 1 for n in NAMES):
            continue
        indices = {n: loss["inputs"][n][0] for n in NAMES}
        gaps = {n: tracks[n]["gaps"][i] for n, i in indices.items()}
        period = loss["frames"]
        if period <= 0 or any(g["start"] != loss["start"] or g["frames"] != period
                              or g["prior_frames"] != period or g["shared_frames"] != period
                              for g in gaps.values()):
            continue
        entry = dict(start=loss["start"], frames=period, indices=indices, matched=False)
        results.append(entry)
        a, b = pairs["system"][indices["system"]]
        if (b-a != 2*period or any(g["driver_step"] != b-a for g in gaps.values())
                or any(pairs[n][i] != (a, b) for n, i in indices.items())
                or any(sum(x < b and y > a for x, y in edges) != 1 for edges in pairs.values())):
            continue
        i = index.get(a)
        if i is None or index.get(b) != i+2 or not regular(i, i+2, period):
            continue
        whole = sample(i, period)
        # Leave exactly one cycle on each side. In particular, the first
        # cycle after the return may still be charged an xrun.
        sides = {}
        for label, left in (("before", i-3), ("after", i+3)):
            meta = adjacent(clocks, rows, counts, NAMES, pairs, lower, upper, left, left+2, period)
            sides[label] = None
            if meta and regular(min(i, left), max(i+2, left+2), period):
                sides[label] = sample(left, period)
        clear = all(x < y and (x >= b+period or y <= b) for edges in pairs.values() for x, y in edges)
        entry.update(matched=True, offset_ns=rows[i][0]-lower,
                     xruns=delta(i, i+2), returning=delta(i+1, i+2),
                     following=delta(i+2, i+3) if clear and regular(i+2, i+3, period) else None,
                     whole=whole, **sides, change=compare(whole, **sides))
    return results
