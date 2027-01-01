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


def link_returns(runs, data, gaps, tracks):
    """Join by packet number and exact raw boundaries, including failed profiles."""
    from capture_slice_xruns import missing_intervals

    def suffix(name, start, end):
        # Adjacent losses can have different causes. Stop at the first good frame.
        cursor = end
        for a, b in reversed(missing_intervals(tracks[name]["losses"], start, end)):
            if b != cursor:
                break
            cursor = a
        return end-cursor

    zeros = {p["packet"]: p for p in data["zero_reads"]["packets"]}
    returns = {g["packet"]: g for g in gaps}
    for run in runs:
        p = run["packet"]
        if any(n in returns for n in range(p+1, p+run["packets"])):
            raise ValueError("timestamp gap inside continuous silence")
        if p not in returns:
            continue
        gap, raw = returns[p], zeros[p]
        start, width = gap["start"], gap["frames"]
        end = start+width
        if (gap["rejected"][1] or raw["offset"] != width or run["position"] != end
                or raw["wait_ns"] != gap["wait_ns"]):
            raise ValueError("silent return disagrees with timestamp gap")
        system = suffix("system", start, end)
        mic = suffix("microphone", start, end)
        run["preceding_gap"] = dict(start=start, frames=width, wait_ns=gap["wait_ns"],
                                     system_missing_tail=system, shared_missing_tail=min(system, mic),
                                     fully_received=run["read"]["both"] == run["packets"]*PACKET)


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
