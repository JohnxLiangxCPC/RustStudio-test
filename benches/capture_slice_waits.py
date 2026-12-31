"""Cross-check paired worker waits and follower increments under a fixed encoder load."""
import argparse
from collections import Counter
import json
from pathlib import Path

from capture_slice_report import compare, recording_conditions
from capture_slice_xruns import individual, TRACKS
from full_hd_wake import NS, RATE, worker_waits


def threshold(event, target):
    """Compare nanoseconds scaled by RATE, without rounding a fractional period."""
    bounds = [event[name]["capture_minus_server_ns"] for name in TRACKS]
    if all(lo is not None and lo*RATE >= target for lo, _ in bounds):
        return "both_long"
    if any(hi is not None and hi*RATE < target for _, hi in bounds):
        return "below"
    return "unknown"


def classify(event):
    """Prove the threshold on both routes, or disprove it on at least one."""
    wait = threshold(event, event["frames"]*NS)
    rises = [event[name]["xrun_delta"] for name in TRACKS]
    if None in rises:
        xrun = "unknown"
    else:
        xrun = ("neither", "system", "microphone", "both")[(rises[0] > 0) + 2*(rises[1] > 0)]
    return wait, xrun


def input_comparison(sample):
    """Apply a distinct elapsed time to each follower's own counter bounds."""
    span = sample.get("input_spacing_ns")
    if span is None:
        return None
    if type(span) is not int or span <= 0:
        raise ValueError("invalid input notification spacing")
    lo, hi = sample["capture_minus_server_ns"]
    if lo is not None and lo >= span:
        result = "reaches"
    elif hi is not None and hi < span:
        result = "below"
    else:
        result = "unknown"
    return dict(spacing_ns=span, capture_minus_spacing_ns=sample["capture_ns"]-span,
                inside=sample["both_input_signals_inside"], difference=result,
                prior_in_ready=sample["prior_in_ready"], return_in_final=sample["return_in_final"])


def driver_comparison(event):
    """Keep an independent threshold for actual spacing between two driver signals."""
    target = event["frames"]*NS
    spacing = event.get("driver_spacing_ns")
    if spacing is not None and (type(spacing) is not int or spacing <= 0):
        raise ValueError("expected positive driver spacing")
    nominal, xrun = classify(event)
    capture = [event[n]["capture_ns"] for n in TRACKS]
    # Runnable charges can include time outside the final poll. Check
    # signal placement separately, even if that charge exceeds their spacing.
    return dict(start=event["start"], frames=event["frames"], xrun=xrun, nominal=nominal,
                capture_reaches_spacing=None if spacing is None else min(capture) >= spacing,
                signals_inside=[event[n]["both_driver_signals_inside"] for n in TRACKS],
                exit_to_dequeue_ns=[event[n]["exit_to_dequeue_ns"] for n in TRACKS],
                capture_both_long=min(capture)*RATE >= target, capture_ns=capture,
                difference_ns=[event[n]["capture_minus_server_ns"] for n in TRACKS],
                driver_spacing_ns=spacing,
                inputs={n: input_comparison(event[n]) for n in TRACKS},
                actual="unavailable" if spacing is None else threshold(event, spacing*RATE))


def coverage(observation):
    # Two routes can charge the same wait and lose the same mix frames.
    # Classify each shared interval once, regardless of increment magnitude.
    cells = Counter()
    for event in observation["events"]:
        cells[classify(event)] += event["frames"]
    if (sum(cells.values()) + observation["unmatched"] != observation["shared"]
            or sum(v for (w, _), v in cells.items() if w == "both_long") != observation["capture_excess_frames"]):
        raise ValueError("inconsistent paired wait coverage")
    return cells


def table(cells):
    return [dict(wait=w, xrun=x, frames=v) for (w, x), v in sorted(cells.items())]


def matched_load(takes):
    if len(takes) != 4:
        raise ValueError("need four recordings in their original order")
    modes, settings, media = zip(*(recording_conditions(t) for t in takes))
    if modes != modes[::-1] or modes[0] == modes[1] or "inherited" not in modes:
        raise ValueError("unbalanced slice order")
    if len(set(settings)) != 1:
        raise ValueError("changed allocation or timer tracing")
    for take in takes:
        sampler = take["paired_workers"]["sampler"]
        if take.get("gap_trace") is not True or sampler["delay_us"] != 1000 or sampler["cpu_ns"] <= 0:
            raise ValueError("expected uninterrupted paired sampling")
    # Audit each clock, including repeated timestamps. A broken take can
    # invalidate the comparison but must never disappear from its position.
    rows = []
    grouped = {mode: Counter() for mode in modes}
    for take, counts, detail in zip(takes, media, individual(takes), strict=True):
        read = worker_waits(take)
        if read["continuous_clock"] != detail["continuous_clock"] or read["shared"] != counts["shared"]:
            raise ValueError("clock or loss mismatch")
        if ("driver_deadlines" in take
                and take["driver_deadlines"]["duplicate_rows"] != detail.get("repeated_edges", 0)):
            raise ValueError("timer and profiler disagree on repeated clocks")
        cells = coverage(read)
        row = dict(take=detail["take"], mode=detail["mode"], continuous_clock=detail["continuous_clock"],
                   **counts, unmatched=read["unmatched"], cells=table(cells))
        if row["continuous_clock"]:
            worker = take["worker"]
            row["intervals"] = [driver_comparison(event) for event in read["events"]]
            row["worker"] = {k: worker[k] for k in ("span_us", "cpu_us", "wait_us", "xruns")}
            grouped[row["mode"]].update(cells)
        else:
            row["repeated_edges"] = detail["repeated_edges"]
        rows.append(row)
    result = dict(takes=rows, rejected=[r["take"] for r in rows if not r["continuous_clock"]])
    if not result["rejected"]:
        totals = compare(takes)
        for mode, cells in grouped.items():
            totals[mode].update(cells=table(cells), unmatched=totals[mode]["shared"]-sum(cells.values()))
        result["comparison"] = totals
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    try:
        result = matched_load(json.loads(args.report.read_bytes())["takes"])
    except (KeyError, TypeError, ValueError, IndexError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2))
    if result["rejected"]:
        parser.exit(1, "repeated clock in recording order, withholding pooled comparison\n")
