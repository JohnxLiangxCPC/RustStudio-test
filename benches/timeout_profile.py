"""Bound recorded PipeWire counter changes by the rejected producer send."""
from probe_drivers import NODES, verify
from rotation_timing import retry_clock


def counter_window(readings, first, last, end):
    """Count a retry increment only when both readings are inside the retry."""
    present = [(stamp, count) for stamp, count in readings if count is not None]
    if any(b < a for (_, a), (_, b) in zip(present, present[1:])):
        raise ValueError("decreasing timeout xrun count")

    def delta(values):
        if len(values) > 1:
            return values[-1][1] - values[0][1]
        return None

    prior = [v for v in present if v[0] < first]
    inside = [v for v in present if last <= v[0] <= end]
    total, before, during = map(delta, (present, prior, inside))
    return dict(observations=len(present), absent=len(readings)-len(present),
                last_before_timeout_ns=end-present[-1][0] if present else None,
                xruns=total, before=before, retry=during, retry_observations=len(inside),
                unassigned=None if total is None else total-(before or 0)-(during or 0))


def deadline_profile(records, graph, start, output, blocked, points):
    from native_external_load import Competition
    from pipewire_retry_recording import worker_intervals

    end, upper = retry_clock(output, blocked)
    first = end - blocked["elapsed_ns"]
    last = upper - blocked["elapsed_ns"]
    if not start < first <= last < end:
        raise ValueError("unresolved timeout clock")
    capture, startup = Competition.profile_start(records, graph, start, end)
    if not capture < first or len(points) < 2 or not capture <= points[0][0] < points[-1][1] <= end:
        raise ValueError("missing capture period before queue timeout")
    selection = dict(separate="shared", switch=True)
    ticks = verify(records, capture, end, graph, selection, sequence=True, driver_counts=True,
                   upstream=("test-output", "tone-mic"))["system"]
    periods = [b["sequence"] - a["sequence"] for a, b in zip(ticks, ticks[1:])]
    if min(periods) < 1:
        raise ValueError("timeout profiler sequence did not advance")

    def observations(node):
        values = [(t["stamp"], t["inputs"].get(node) if node else t.get("driver_xruns")) for t in ticks]
        return counter_window(values, first, last, end)

    nodes = dict(driver=None, system=NODES[0], microphone=NODES[1], monitor="test-output", source="tone-mic")
    counters = {key: observations(node) for key, node in nodes.items()}
    for key in ("system", "microphone"):
        if counters[key]["xruns"] != selection["drivers"][key]["xruns"]:
            raise ValueError("timeout input count disagrees with driver trace")
    # schedstat was sampled earlier. Do not extrapolate its counters to the deadline.
    costs = worker_intervals(points)
    worker = [dict(start_before_ns=end-left[1], end_before_ns=end-right[0], span_ns=span,
                   cpu_ns=cpu, runnable_wait_ns=wait, slices=slices)
              for left, right, (span, cpu, wait, slices) in zip(points[:-1], points[1:], costs, strict=True)]
    return dict(startup=startup, observed_ns=end-capture, cycles=len(ticks), missed_cycles=sum(periods)-len(periods),
                retry_cycles=sum(last <= t["stamp"] <= end for t in ticks),
                uncertain_cycles=sum(first <= t["stamp"] < last for t in ticks),
                last_cycle_before_ns=end-ticks[-1]["stamp"], counters=counters, worker=worker)
