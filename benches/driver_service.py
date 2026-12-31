"""Bound scheduler charges around anomalous private driver timer requests."""

from bisect import bisect_left, bisect_right


def bracket(samples, lower, upper, origin, start, end):
    """The log truncates timestamps to us. Keep both extremes at each endpoint."""
    a, b = start
    c, d = end
    if not lower <= a <= b < c <= d <= upper:
        return None
    limits = samples.bounds(a, b, c, d)
    result = {}
    for name in ("server", "capture"):
        result[name] = [reading[name][1] if reading else None for reading in
                        (limits["inner"], limits["outer"])]
    # Only classify adjacent reads fully contained in every possible interval.
    # A charge is observed between reads, not necessarily incurred there.
    rows = samples.rows
    first = bisect_left(rows, b, key=lambda r: r[0])
    last = bisect_right(rows, c, key=lambda r: r[1])-1
    if first < last:
        peak, left = max(((rows[i+1][2][1]-rows[i][2][1], i) for i in range(first, last)),
                         key=lambda p: p[0])
        result["intervals"] = last-first
        if peak:
            result["peak"] = dict(wait_ns=peak, earliest_ns=rows[left][0]-origin,
                                  latest_ns=rows[left+1][1]-origin)
    return result


def recovery_reads(trace, samples, lower, upper):
    """Retain the actual sample identities bracketing each driver recovery."""
    rows = samples.rows
    first = rows[0]
    result = []
    for event in trace.get("timeline", ()):
        # Keep one slot per event even if its ready time is missing.
        result.append(None)
        if "ready_ns" not in event:
            continue
        ready = lower + event["offset_ns"] + event["ready_ns"]
        if not lower <= ready <= upper:
            continue
        left = bisect_right(rows, ready, key=lambda r: r[1])-1
        right = bisect_left(rows, ready, key=lambda r: r[0])
        if not 0 <= left < right < len(rows):
            continue
        # Preserve a straddling read as well. Two recoveries may share
        # only one of its two adjacent counter increments.
        result[-1] = [
            dict(index=i, start_ns=rows[i][0]-lower, end_ns=rows[i][1]-lower,
                 server_ns=rows[i][2][1]-first[2][1], capture_ns=rows[i][3][1]-first[3][1])
            for i in range(left, right+1)]
    return result


def observe(trace, samples, lower, upper):
    """Separate repeated and missing profiler stamps. Export only relative times."""
    rows = []
    for key in ("absent", "repeats", "single_recoveries"):
        for entry in trace.get(key, ()):
            offset = entry["offset_ns"]
            target = lower+offset
            before = target+entry["log_minus_target_ns"]
            following = entry.get("next_log_minus_target_ns")
            row = dict(offset_ns=offset, copies=entry["copies"])
            rows.append(row)
            if following is None:
                continue
            after = target+following
            if after < before or not lower <= target <= upper:
                raise ValueError("unordered timer evidence")
            start = before, before+999
            end = after, after+999
            at = target, target
            row["logs"] = bracket(samples, lower, upper, target, start, end)
            # A delayed request can be logged after its own deadline.
            # Never claim a split without a strictly interior target.
            if start[1] < target < end[0]:
                row["before_target"] = bracket(samples, lower, upper, target, start, at)
                row["after_target"] = bracket(samples, lower, upper, target, at, end)
            events = [e for e in trace.get("timeline", ()) if e["offset_ns"] == offset]
            if len(events) == 1 and "ready_ns" in events[0]:
                ready = target+events[0]["ready_ns"]
                if start[1] < ready < end[0]:
                    row["ready_ns"] = ready-target
                    row["to_ready"] = bracket(samples, lower, upper, target, start, (ready, ready))
                    row["from_ready"] = bracket(samples, lower, upper, target, (ready, ready), end)
    return sorted(rows, key=lambda row: row["offset_ns"])
