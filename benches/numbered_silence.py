"""Locate accepted digital silence relative to labels, mixer reads and xrun counters."""
from numbered_coverage import expand
from numbered_returns import PACKET
from numbered_route import ROLES


def delivery_counts(rows, totals):
    """Sum only disjoint, forward edges with an exact result at every step."""
    if any(e["step"] <= 0 or e["delivery"] is None for e in rows):
        return None
    result = {}
    for role in ROLES:
        intervals = [e["delivery"][role] for e in rows]
        if any(a != b for a, b in intervals):
            result[role] = None
            continue
        value = sum(a for a, _ in intervals)
        if value > totals[role]:
            raise ValueError("zero run increments exceed whole interval")
        result[role] = value
    return result


def summarize(data, refused, route):
    labels = expand(data)
    evidence = data["zero_reads"]
    packets = {v["packet"]: v for v in evidence["packets"]}
    events = {e["packet"]: e for e in route.get("events", [])}
    result = []
    for run in evidence["runs"]:
        if run["mask"] != 3:
            continue
        start = run["packet"]
        stop = start+run["count"]
        # Only the immediate verified accepted packets can bracket the run.
        prior = labels.get(start-1) if start-1 not in refused else None
        following = labels.get(stop) if stop not in refused else None
        skip = following-prior-PACKET if None not in (prior, following) else None
        detail = dict(packet=start, packets=run["count"], position=run["start"],
                      source_skip=skip, read=run["read"], xruns=None)
        if route["status"] == "observed" and start:
            rows = [events[p] for p in range(start, stop)]
            for i, row in enumerate(rows):
                p = start+i
                if (not row["zero"] or row["rejected"] or row["step"] != packets[p]["cycle_step"]
                        or i and packets[p]["offset"] != 0):
                    raise ValueError("inconsistent raw zero run")
                if i and row["step"] == PACKET and rows[i-1]["after"] != row["delivery"]:
                    raise ValueError("following window differs from next delivery")
                if i and rows[i-1]["step"] == PACKET and rows[i-1]["delivery"] != row["before"]:
                    raise ValueError("preceding window differs from previous delivery")
            if "timing" in rows[0]:
                from numbered_timing import run_timing
                detail["timing"] = run_timing(rows, ROLES)
            detail["xruns"] = dict(before=rows[0]["before"],
                                   deliveries=delivery_counts(rows, route["totals"]),
                                   after=rows[-1]["after"])
        result.append(detail)
    return result
