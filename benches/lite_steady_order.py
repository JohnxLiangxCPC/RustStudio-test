"""Order upstream and capture xrun observations on a single PipeWire driver."""
from collections import Counter, defaultdict

from pipewire_cycles import ticks as frame


def compare(cycles, node, source, upstream):
    """Use two preceding cycles and the one after each matched packet return.

    A counter edge can occur in multiple gap windows. Count it only once per
    upstream node, while reporting the first observation separately per gap.
    """
    if len(cycles) < 2 or not upstream or node in upstream or len(set(upstream)) != len(upstream):
        raise ValueError("invalid driver inputs")
    deltas = {}
    for key in (node, *upstream):
        counts = [c["inputs"].get(key) for c in cycles]
        if any(type(v) is not int or v < 0 for v in counts):
            raise ValueError("missing xrun counter")
        deltas[key] = [b-a for a, b in zip(counts, counts[1:])]
        if any(v < 0 for v in deltas[key]):
            raise ValueError("decreasing xrun counter")

    def connected(a, b):
        return (a["sequence"]+1 == b["sequence"] and a["duration"] > 0
                and frame(a["stamp"])+a["duration"] == frame(b["stamp"]))

    valid = [connected(a, b) for a, b in zip(cycles, cycles[1:])]
    first = Counter()
    windows = defaultdict(list)
    for row in source["rows"]:
        if row["scope"] != "matched":
            first["unmatched"] += 1
            continue
        a, b = row["ticks"]
        if not 0 <= a < b < len(cycles)-1 or not all(valid[a:b+1]):
            raise ValueError("invalid matched driver interval")
        if (sum(deltas[node][a:b]) != row["xruns"]
                or deltas[node][b] != row["next_xruns"]):
            raise ValueError("inconsistent capture edge totals")
        if a < 2 or not all(valid[a-2:a]):
            first["incomplete"] += 1
            continue
        capture = next((i for i in range(a, b) if deltas[node][i]), None)
        if capture is None:
            first["no_capture_rise"] += 1
            continue
        earliest = None
        for i in range(a-2, b+1):
            relation = "before" if i < capture else "same" if i == capture else "after"
            windows[i].append(relation)
            if earliest is None and any(deltas[k][i] for k in upstream):
                earliest = relation
        first[earliest or "quiet"] += 1

    if source["omitted"]:
        first["omitted"] = source["omitted"]
    nodes = {}
    for key in upstream:
        totals = Counter()
        for i, delta in enumerate(deltas[key]):
            if not delta:
                continue
            matches = windows.get(i)
            if not valid[i]:
                bucket = "discontinuous"
            elif not matches:
                bucket = "outside_compared"
            else:
                bucket = matches[0] if len(matches) == 1 else "shared"
            totals[bucket] += delta
        nodes[key] = dict(totals)
    return dict(first=dict(first), nodes=nodes)
