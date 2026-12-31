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
    expected = sorted(trace["absent"] + trace["repeats"], key=lambda x: x["offset_ns"])
    if len(expected) != trace["timer_only"]+trace["repeat_groups"]:
        raise ValueError("truncated timer detail")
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


def analyze(take):
    trace = take["driver_deadlines"]
    paired = take["paired_workers"]
    detail = details(trace, paired)
    if take["stage"] == "complete" and "discontinuity" not in take:
        if any(count(trace[k]) for k in ("duplicate_rows", "repeat_groups", "timer_only", "profiler_only")):
            raise ValueError("conflicting continuous profile")
        return dict(continuous_clock=True, windows=[], observed=detail is not None)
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
    return dict(continuous_clock=False, windows=rows, observed=detail is not None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps([analyze(t) for t in json.loads(args.report.read_bytes())["takes"]], indent=2))
    except (KeyError, TypeError, ValueError, IndexError, OSError) as exc:
        parser.error(str(exc))
