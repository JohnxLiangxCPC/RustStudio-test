"""Check which gaps on a single recording timeline ended in the same native poll."""
from collections import Counter
import re

from fixture_cadence import TRACKS
from fixture_delivery import describe
from fixture_intact_report import summarize
from full_hd_return_order import bounds, compare
from full_hd_wake import both_inside


def validate(tracks):
    request = None
    for name in TRACKS:
        last = 0
        for gap in tracks[name]["gaps"]:
            d = gap["dispatch"]
            span = d.get("iteration")
            if span is None:
                continue
            a, b, ms = (span[k] for k in ("prior", "returning", "request_ms"))
            count = d.get("intervening")
            if (any(type(t) is not int for t in (a, b, ms, count))
                    or not 0 < a < b < 2**64-1 or a < last or b-a-1 != count
                    or not 0 <= ms < 2**32 or request not in (None, ms)):
                raise ValueError("inconsistent worker iteration span")
            request, last = ms, b
    return request


def attach(text, tracks):
    """The two endpoints are numbered by the worker, not by either input."""
    lines = text.splitlines()
    if not any(line.startswith(f"{name} worker iteration:") for name in TRACKS for line in lines):
        return  # legacy recording
    for name in TRACKS:
        prefix = f"{name} worker iteration:"
        rows = [s for s in lines if s.startswith(prefix)]
        polls = [s for s in lines if s.startswith(f"{name} gap poll:")]
        for index, (gap, line, poll) in enumerate(zip(tracks[name]["gaps"], rows, polls, strict=True)):
            match = re.fullmatch(prefix+rf" {index} (?:unavailable|([0-9]{{1,20}}) to ([0-9]{{1,20}}), "
                                 r"request ([0-9]{1,10}) ms)", line)
            if not match or not poll.startswith(f"{name} gap poll: {index} "):
                raise ValueError("invalid worker iteration index")
            d = gap["dispatch"]
            if match[1] is None:
                d["iteration"] = None
                continue
            a, b, ms = map(int, match.groups())
            if ", poll request " in poll and not poll.endswith(f", poll request {ms} ms"):
                raise ValueError("inconsistent poll request")
            d["iteration"] = dict(prior=a, returning=b, request_ms=ms)
    validate(tracks)


def shared_window(left, orders, exits, duration):
    """Compare one observed schedstat delta with all four notifications."""
    wait = left["wait_ns"]
    if wait is None:
        return None
    if type(wait) is not int or wait < 0:
        raise ValueError("invalid runnable wait")
    prior = [o.get("prior_input_ns") for o in orders]
    returning = [o.get("return_input_ns") for o in orders]
    if None in prior or None in returning:
        return None
    if (any(type(t) is not int for t in prior+returning)
            or not max(prior) < orders[0]["scheduled_ns"] <= min(returning)):
        raise ValueError("input notifications outside the shared cycle")
    # Both brackets contain a single wait exit on the same timeline.
    low = max(pair[0] for pair in exits)
    high = min(pair[1] for pair in exits)
    first, last = min(prior), max(returning)
    span = last-first
    return dict(span_ns=span, runnable_ns=wait, reaches_span=wait >= span,
                short=wait*48000 < left["frames"]*10**9,
                inside=both_inside([low, high], duration, first, last),
                exit_minus_last_ns=[low-last, high-last])


def recorded_spans(text, tracks):
    """Count shared mix frames from the recorder, without assigning driver cycles."""
    from full_hd_dispatch import shared_clocks

    attach(text, tracks)
    counts = dict(both=0, returning_only=0, system_first=0, mic_first=0, unknown=0)
    limits = dict(within=0, above=0, unknown=0)
    for (_, width), (a, left), (b, right) in shared_clocks(text, tracks):
        if a is None or a != b:
            continue
        row = identity(left, right)
        state = row["state"]
        if state == "same":
            state = "both" if row["same_prior"] else "returning_only"
            limits[row["limit"]] += width
        counts[state] += width
    return dict(frames=counts, shared_wait=limits)


def identity(left, right):
    """Compare two traces of a shared loss without relying on the profiler."""
    dispatches = [g["dispatch"] for g in (left, right)]
    a, b = [d.get("iteration") for d in dispatches]
    if a is None or b is None:
        return dict(state="unknown")
    result = dict(same_prior=a["prior"] == b["prior"])
    if a["returning"] != b["returning"]:
        return dict(state="system_first" if a["returning"] < b["returning"] else "mic_first", **result)
    result["state"] = "same"
    if result["same_prior"] and left["wait_ns"] != right["wait_ns"]:
        raise ValueError("different runnable waits for the same worker interval")
    phases = [d.get("poll_ns") or {} for d in dispatches]
    if any("wait" not in p for p in phases):
        return dict(limit="unknown", **result)
    for k in ("before", "wait", "after"):
        x, y = [p[k] for p in phases]
        if type(x) is not int or type(y) is not int or not 0 <= x == y < 2**32:
            raise ValueError("same iteration has different wait phases")
    result["limit"] = "within" if phases[0]["wait"] <= a["request_ms"]*10**6 else "above"
    return result


def pair(left, right):
    """Called only for matched gaps at the same mix position and return cycle."""
    result = identity(left, right)
    if result["state"] != "same" or result["limit"] == "unknown":
        return result
    dispatches = [g["dispatch"] for g in (left, right)]
    phases = [d["poll_ns"] for d in dispatches]
    orders = [d.get("order") or {} for d in dispatches]
    if any(not o for o in orders):
        return result
    if (type(orders[0]["scheduled_ns"]) is not int or orders[0]["scheduled_ns"] != orders[1]["scheduled_ns"]
            or any(orders[0].get(k) != orders[1].get(k) for k in ("prior_driver_ns", "return_driver_ns"))):
        raise ValueError("different driver references")
    exits = [bounds(o, "exit_ns") for o in orders]
    if None in exits:
        return result
    if compare(*exits) != "overlap":
        raise ValueError("disjoint exit clocks for one iteration")
    # Keep each route's own calibration bounds for signal and wake ordering.
    rows = [describe(g) for g in (left, right)]
    if result["same_prior"]:
        result["window"] = shared_window(left, orders, exits, phases[0]["wait"])
    result["wakes"] = [r["state"] for r in rows]
    result["inside"] = [r.get("both_in_final") for r in rows]
    result["elapsed_ns"] = phases[0]["wait"]
    result["exit_minus_return_ns"] = [r.get("exit_minus_signal_ns") for r in rows]
    result["wake_to_delivery_ns"] = [r.get("delivery_minus_awake_ns") for r in rows]
    return result


def report(take):
    checked = summarize(take)
    if not checked["verified"]:
        return dict(verified=False, stage=take["stage"])
    tracks = take["cycles"]
    request = validate(tracks)
    states = Counter()
    rows = []
    windows = take["period_workers"]["gap_windows"]
    for item in take["one_packet"]:
        if not item["matched"]:
            states["unmatched"] += 1
            continue
        indices = item["indices"]
        row = pair(*(tracks[k]["gaps"][indices[k]] for k in TRACKS))
        states[row["state"]] += 1
        waits = [windows[k][indices[k]]["paired"] for k in TRACKS]
        rows.append(dict(start=item["start"], waits=waits, **row))
    return dict(verified=True, request_ms=request, states=dict(states), rows=rows)


if __name__ == "__main__":
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    print(json.dumps(report(json.loads(parser.parse_args().file.read_text(encoding="utf-8")))))
