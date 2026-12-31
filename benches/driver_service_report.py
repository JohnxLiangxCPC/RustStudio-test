"""Reconcile private service timing without repairing a repeated driver clock."""
import argparse
import json
from pathlib import Path

from full_hd_empty_schedule import WORKERS, bounds
from full_hd_repeat_report import audit, count, overlap


def values(sample, name):
    return sample[name]["wait_ns"] if sample else [None, None]


def difference(total, prefix):
    """The intervals share a start. Subtract outer from inner and vice versa."""
    lo, hi = total
    a, b = prefix
    # Both inner samples use the same first read, as do the outer samples.
    if any(x is not None and y is not None and x < y for x, y in ((lo, a), (hi, b), (hi, a))):
        raise ValueError("prefix exceeds whole scheduling interval")
    return [None if None in (lo, b) else max(0, lo-b), None if None in (hi, a) else hi-a]


def phases(window, sample):
    period = window["steps"][0]["duration"]
    whole = bounds(sample["whole"], period)
    initial = bounds(sample.get("initial"), period)
    result = {}
    for name in WORKERS:
        full = values(whole, name)
        start = values(initial, name)
        result[name] = dict(whole=full, initial=start, remaining=difference(full, start))
    return result


def crossing(sample, split_ns, span_ns):
    """Bound counter charges between the reads enclosing the first step's end."""
    initial, whole = sample.get("initial"), sample["whole"]
    if not initial or not whole or any(row[side] is None for row in (initial, whole)
                                       for side in ("inner", "outer")):
        return None
    # Inner and outer use the same two starting reads for both intervals.
    # The outer-minus-inner width is a sum of the charges at the start
    # and at the respective endpoint. The shared start contributes no more
    # than the entire width of the longer measurement.
    if not 0 < count(split_ns) < count(span_ns):
        raise ValueError("invalid interior timestamp")
    for reading, duration in ((initial, split_ns), (whole, span_ns)):
        inside, outside = (reading[k] for k in ("inner", "outer"))
        a, b = map(count, inside["span_ns"])
        c, d = map(count, outside["span_ns"])
        if not (a <= b <= duration <= c <= d and
                0 < count(inside["intervals"]) <= count(outside["intervals"])):
            raise ValueError("inconsistent sample bracket")
    for side in ("inner", "outer"):
        if (initial[side]["intervals"] > whole[side]["intervals"]
                or any(x > y for x, y in zip(initial[side]["span_ns"], whole[side]["span_ns"], strict=True))):
            raise ValueError("sample prefix longer than whole")
    earliest = initial["inner"]["span_ns"][0]-split_ns
    latest = initial["outer"]["span_ns"][1]-split_ns
    result = dict(relative_ns=[earliest, latest])
    for name in WORKERS:
        delta = initial["outer"][name][1]-initial["inner"][name][1]
        limit = whole["outer"][name][1]-whole["inner"][name][1]
        result[name] = [max(0, delta-limit), delta]
    return result


def read_interval(row, start, end):
    if row is None:
        return None
    if start >= end:
        raise ValueError("invalid timer interval")
    for name in WORKERS:
        lo, hi = row[name]
        if lo is not None:
            count(lo)
        if hi is not None and count(hi) < (lo or 0):
            raise ValueError("inverted timer wait")
    peak = row.get("peak")
    lo = row["server"][0]
    if (any((a is None) != (b is None) for a, b in zip(row["server"], row["capture"], strict=True))
            or (lo is None) != ("intervals" not in row)):
        raise ValueError("incomplete paired interval")
    if lo is not None and not count(row["intervals"]):
        raise ValueError("missing timer samples")
    if (peak is not None) != bool(lo):
        raise ValueError("missing or unexpected service peak")
    if peak:
        a, b = peak["earliest_ns"], peak["latest_ns"]
        if (type(a) is not int or type(b) is not int or not start <= a <= b <= end
                or not 0 < count(peak["wait_ns"]) <= lo <= row["intervals"]*peak["wait_ns"]):
            raise ValueError("inconsistent service peak")
    return row


def split_charge(logs, head, tail):
    """Counter change between the last read before a split and the first after it."""
    if not logs or not head or not tail:
        return None
    result = {}
    for name in WORKERS:
        # Inner spans exclude the crossing. Outer spans include it twice.
        # Cancellation is exact because both splits use the same timeline.
        estimates = []
        for edge, sign in ((0, 1), (1, -1)):
            whole, first, last = [row[name][edge] for row in (logs, head, tail)]
            if None in (whole, first, last):
                continue
            change = sign*(whole-first-last)
            if change < 0 or max(first, last) > whole:
                raise ValueError("timer split disagrees with enclosing observations")
            estimates.append(change)
        if not estimates:
            return None
        if len(set(estimates)) != 1:
            raise ValueError("inner and outer crossing charges disagree")
        result[name] = estimates[0]
    return result


def details(trace, paired):
    """Reject incomplete rows instead of treating an older report as measured zero."""
    if "timer_charges" not in paired:
        return None
    expected = trace["absent"] + trace["repeats"]
    if (len(trace["absent"]) != count(trace["timer_only"])
            or len(trace["repeats"]) != count(trace["repeat_groups"])
            or any(count(e["copies"]) for e in trace["absent"])
            or any(count(e["copies"]) < 2 for e in trace["repeats"])):
        raise ValueError("truncated timer detail")
    if "single_recoveries" in trace:
        single = trace["single_recoveries"]
        totals = trace["recovery"]
        if len(single) != count(totals["flagged"])-count(totals["on_repeated_time"]):
            raise ValueError("missing singleton recovery")
        for entry in single:
            event, = entry["events"]
            if (count(entry["copies"]) != 1 or event["recover"] is not True or event["cycle_delta"] != 0
                    or "log_minus_target_ns" not in entry):
                raise ValueError("invalid singleton recovery")
            if "timeline" in trace:
                row, = [r for r in trace["timeline"] if r["offset_ns"] == entry["offset_ns"]]
                if row["status"] != event["status"]:
                    raise ValueError("inconsistent singleton status")
        expected += single
    expected.sort(key=lambda x: x["offset_ns"])
    output = {}
    for timer, data in zip(expected, paired["timer_charges"], strict=True):
        offset = count(timer["offset_ns"])
        if (offset in output or count(data["offset_ns"]) != offset
                or count(data["copies"]) != timer["copies"]):
            raise ValueError("misplaced timer observation")
        output[offset] = dict(data)
        fields = {"offset_ns", "copies"}
        if "next_log_minus_target_ns" in timer:
            a, b = timer["log_minus_target_ns"]+999, timer["next_log_minus_target_ns"]
            output[offset].update(log_ns=[a-999, a], next_log_ns=[b, b+999])
            fields.add("logs")
            logs = read_interval(data["logs"], a, b)
            splits = []
            if a < 0 < b:
                splits.append(("before_target", "after_target", 0))
            entries = [e for e in trace.get("timeline", ()) if e["offset_ns"] == offset]
            if len(entries) == 1 and "ready_ns" in entries[0]:
                ready = entries[0]["ready_ns"]
                if a < ready < b:
                    if type(data.get("ready_ns")) is not int or data["ready_ns"] != ready:
                        raise ValueError("changed driver entry time")
                    fields.add("ready_ns")
                    splits.append(("to_ready", "from_ready", ready))
            for left, right, split in splits:
                fields.update((left, right))
                head = read_interval(data[left], a, split)
                tail = read_interval(data[right], split, b)
                key = "target_charge_ns" if left == "before_target" else "ready_charge_ns"
                output[offset][key] = split_charge(logs, head, tail)
        if set(data) != fields:
            raise ValueError("unexpected timer evidence")
    return output


def recovery_edges(entries, paired):
    """Count each observed wait increment once, including partially shared pairs."""
    total = paired["total"]
    size = count(paired["samples"])
    if size < 2 or count(total["intervals"]) != size-1:
        raise ValueError("invalid recovery sample count")
    samples, owners, unobserved = {}, {}, []

    def delta(a, b):
        return {key: b[key+"_ns"]-a[key+"_ns"] for key in WORKERS}

    for n, (entry, group) in enumerate(zip(entries, paired["recovery_reads"], strict=True)):
        if group is None:
            unobserved.append(n)
            continue
        if len(group) not in (2, 3) or type(entry["ready_ns"]) is not int:
            raise ValueError("invalid recovery sample group")
        ready = count(entry["offset_ns"]) + entry["ready_ns"]
        for pos, row in enumerate(group):
            index = count(row["index"])
            if index >= size or index != group[0]["index"]+pos or samples.setdefault(index, row) != row:
                raise ValueError("conflicting recovery sample identity")
            start, end = row["start_ns"], row["end_ns"]
            if (type(start) is not int or type(end) is not int or start > end
                    or pos == 0 and end > ready or pos == len(group)-1 and start < ready
                    or pos == 1 and len(group) == 3 and not start < ready < end):
                raise ValueError("recovery time outside sample bracket")
            for name in WORKERS:
                value = count(row[name+"_ns"])
                limit = count(total[name][1])
                if value > limit or index == 0 and value or index == size-1 and value != limit:
                    raise ValueError("recovery counter outside recording")
            if pos:
                owners.setdefault(index-1, []).append(n)
        charge = entry["charge_ns"]
        if charge is not None and charge != delta(group[0], group[-1]):
            raise ValueError("recovery counter and timer split disagree")

    previous = None
    for index in sorted(samples):
        row = samples[index]
        if previous and (row["start_ns"] < previous["end_ns"] or min(delta(previous, row).values()) < 0):
            raise ValueError("out-of-order recovery readings")
        previous = row
    edges = [dict(left=i, entries=owners[i], wait_ns=delta(samples[i], samples[i+1])) for i in sorted(owners)]
    # This total covers only the measured union, never the full pause.
    waits = {k: sum(edge["wait_ns"][k] for edge in edges) for k in WORKERS} if edges else None
    return dict(unobserved=unobserved, edges=edges, observed_wait_ns=waits)


def analyze(take):
    trace = take["driver_deadlines"]
    paired = take["paired_workers"]
    detail = details(trace, paired)
    recovery = {}
    if "timeline" in trace and "recovery" in trace:
        if len(trace["timeline"]) != count(trace["recovery"]["flagged"]):
            raise ValueError("incomplete recovery timeline")
        # Never borrow a counter from an adjacent or repeated timestamp.
        recovery["entries"] = [
            dict(offset_ns=e["offset_ns"], ready_ns=e.get("ready_ns"),
                 charge_ns=(detail or {}).get(e["offset_ns"], {}).get("ready_charge_ns"))
            for e in trace["timeline"]]
    if "recovery_reads" in paired and "entries" in recovery:
        recovery["read_coverage"] = recovery_edges(recovery["entries"], paired)
    if detail is not None and "single_recoveries" in trace:
        # Only strict interior targets belong to a repeat window. Keep
        # singletons in one dedicated list even if two windows touch.
        recovery["singletons"] = [detail.pop(row["offset_ns"]) for row in trace["single_recoveries"]]
    if take["stage"] == "complete" and "discontinuity" not in take:
        if any(count(trace[k]) for k in ("duplicate_rows", "repeat_groups", "timer_only", "profiler_only")):
            raise ValueError("conflicting continuous profile")
        return dict(continuous_clock=True, windows=[], observed=detail is not None, **recovery)
    proof = audit(take)
    data = take["discontinuity"]["unaligned"]
    rows = []
    used = set()
    for w, sample, checked in zip(data["repeat_details"], paired["repeats"], proof["timer_windows"], strict=True):
        start = w["offset_ns"]
        row = dict(offset_ns=start, span_ns=w["span_ns"], copies=checked["copies"],
                   initial_ns=w["steps"][0]["elapsed_ns"], waits=phases(w, sample), xruns=w["xruns"],
                   overlap={n: overlap(take, w, n) for n in ("system", "microphone")})
        row["crossing"] = crossing(sample, row["initial_ns"], row["span_ns"])
        if detail is not None:
            row["requests"] = [v for k, v in detail.items() if start < k < start+w["span_ns"]]
            used.update(x["offset_ns"] for x in row["requests"])
        rows.append(row)
    if detail is not None and set(detail) != used:
        raise ValueError("timer outside repeated windows")
    return dict(continuous_clock=False, windows=rows, observed=detail is not None, **recovery)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps([analyze(t) for t in json.loads(args.report.read_bytes())["takes"]], indent=2))
    except (KeyError, TypeError, ValueError, IndexError, OSError) as exc:
        parser.error(str(exc))
