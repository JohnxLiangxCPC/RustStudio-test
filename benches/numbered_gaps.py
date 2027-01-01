"""Compare raw system gaps with verified source steps on the same deliveries."""
from collections import Counter

from capture_slice_xruns import missing_intervals, number
from full_hd_empty_returns import counter_range, waited_period
from numbered_coverage import expand
from numbered_returns import PACKET


def gap_report(take):
    data = take["numbered_returns"]
    labels = expand(data)
    packets = data["gap_packets"]
    continuous = take["stage"] == "complete"
    tracks = take["cycles" if continuous else "packets"]
    gaps = tracks["system"]["gaps"]
    rejected = {row["packet"]: row for row in take["rejections"]["system"]["rows"]}
    bounds = take.get("discontinuity", {}).get("unaligned", {}).get("gap_bounds", {}).get("system")
    if bounds is not None and len(bounds) != len(gaps):
        raise ValueError("xrun bounds differ from system gap count")
    if any(not 0 < number(p) < data["packets"] for p in packets) or packets != sorted(set(packets)):
        raise ValueError("invalid gap delivery order")

    neighbors = {i: [] for i in rejected}
    rows = []
    for i, (p, gap) in enumerate(zip(packets, gaps, strict=True)):
        for k, role in ((p-1, "prior"), (p, "returning"), (p+1, "following")):
            if k in neighbors:
                neighbors[k].append(dict(gap=i, role=role))
        start, size = gap["start"], number(gap["frames"])
        if not size or gap["prior_frames"] != PACKET:
            raise ValueError("invalid raw system gap")
        xruns = None
        if continuous and gap.get("aligned") and gap.get("xrun_delta") is not None:
            xruns = [number(gap["xrun_delta"])]*2
        elif bounds is not None:
            xruns = counter_range(bounds[i])
        own, peer = (missing_intervals(tracks[name]["losses"], start, start+size)
                     for name in ("system", "microphone"))
        shared = sum(max(0, min(b, d)-max(a, c)) for a, b in own for c, d in peer)
        # Use raw deliveries at exactly this timestamp edge. A step of
        # zero below means continuous labels, independent of clock policy.
        before, returned = labels.get(p-1), labels.get(p)
        skip = None if before is None or returned is None else returned-before-PACKET
        rows.append(dict(packet=p, start=start, frames=size, labels=[before, returned], source_skip=skip,
                         rejected=[p-1 in rejected, p in rejected], following_rejected=p+1 in rejected,
                         system_only=sum(b-a for a, b in own)-shared, shared=shared,
                         xruns=xruns, wait_ns=gap["wait_ns"], waited_period=waited_period(gap)))
    if any(neighbors[i] != row["neighbors"] for i, row in rejected.items()):
        raise ValueError("inconsistent rejection neighbors")

    # Account for every other delivery boundary once. The absence of a
    # forward timestamp gap alone does not establish an exact clock step.
    returns = set(packets)
    other = Counter()
    for p in range(1, data["packets"]):
        if p in returns:
            continue
        if p in rejected or p-1 in rejected:
            other["rejected_edge"] += 1
        elif p not in labels or p-1 not in labels:
            other["unknown"] += 1
        else:
            skip = labels[p]-labels[p-1]-PACKET
            other["forward" if skip > 0 else "overlap" if skip < 0 else "continuous"] += 1
    return dict(gaps=rows, other_edges=dict(other))
