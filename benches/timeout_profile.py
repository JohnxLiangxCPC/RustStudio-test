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


def attach_profile(prefix, profiler, raw, graph, start, output, points, extra, *, cut_pairs=None):
    """Preserve verified MP4 evidence when the separate profiler check fails."""
    import json
    import signal
    import subprocess
    from native_external_load import AmbiguousDriverRepeat
    from rotation_timing import UnexpectedQueueTimeout

    try:
        profiler.send_signal(signal.SIGINT)
        if profiler.wait(timeout=3):
            raise RuntimeError("timeout profiler exit")
        raw.seek(0)
        prefix["profile"] = deadline_profile(json.load(raw), graph, start, output, prefix["timeout"],
                                              points, extra=extra, cut_pairs=cut_pairs,
                                              loss=prefix.get("mix", {}).get("loss"))
    except (OSError, subprocess.TimeoutExpired, RuntimeError, ValueError) as error:
        # Never copy raw profiler JSON, absolute times, or process arguments.
        if isinstance(error, AmbiguousDriverRepeat):
            prefix["profile_error"] = "ambiguous_driver_repeat"
            prefix["driver_repeat"] = error.detail
        else:
            prefix["profile_error"] = type(error).__name__
        raise UnexpectedQueueTimeout(prefix) from error
    if prefix.get("tone_failures") or prefix.get("mix", {}).get("isolation_failure"):
        raise UnexpectedQueueTimeout(prefix)
    return prefix


def sample_timeout_worker(proc, handle):
    """Only sample the disposable timeout fixture, never a normal pressure take."""
    import time
    from worker_trace_pair import sample

    readings = []
    stop = time.monotonic() + .45
    while time.monotonic() < stop and proc.poll() is None:
        try:
            readings.append(sample(handle))
        except ProcessLookupError:
            # The recorder may release the capture thread before draining the MP4.
            break
        time.sleep(.01)
    return readings


def retry_worker(readings, start, end):
    """Only count complete schedstat reads strictly within the known retry."""
    from pipewire_retry_recording import worker_intervals

    covered = [point for point in readings if start <= point[0] and point[1] <= end]
    result = dict(observations=len(covered), sample=None)
    if len(covered) < 2:
        return result
    costs = worker_intervals(covered)
    first, last = covered[0], covered[-1]
    result["sample"] = dict(
        start_after_ns=first[1]-start, end_before_ns=end-last[0],
        span_ns=last[0]-first[1], read_uncertainty_ns=first[1]-first[0]+last[1]-last[0],
        largest_interval_ns=max(x[0] for x in costs),
        cpu_ns=sum(x[1] for x in costs), runnable_wait_ns=sum(x[2] for x in costs),
        slices=sum(x[3] for x in costs))
    return result


def deadline_profile(records, graph, start, output, blocked, points, *, extra=(), cut_pairs=None, loss=None):
    from native_external_load import Competition
    from timeout_wakes import capture_wakes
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
    ticks = verify(records, capture, end, graph, selection, sequence=True, driver_counts=True, capture_wakes=True,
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
    cut = {}
    if cut_pairs is not None:
        from lite_connected import mix_origin
        from timeout_cut import cut_delivery, profile_cut

        if (not loss or len(points) < 3 or len(cut_pairs) != 4
                or not points[1][1] <= cut_pairs[0][0][0] < cut_pairs[-1][1][1] <= points[2][0]):
            raise ValueError("missing or misplaced interruption evidence")
        origin = mix_origin(output)
        cut["interruption"] = profile_cut(cut_pairs, ticks, origin, loss["longest"], first)
        if len(loss["inputs"]) == 1:
            cut["delivery"] = cut_delivery(output, cut_pairs, points, ticks, origin, loss, records)
        else:
            # "shared" is an intersection of the same two inputs, never a third node.
            deliveries = {}
            for name in ("system", "microphone"):
                if name in loss["inputs"]:
                    deliveries[name] = cut_delivery(output, cut_pairs, points, ticks, origin,
                                                    loss, records, source=name)
            cut["deliveries"] = deliveries
    return dict(startup=startup, observed_ns=end-capture, cycles=len(ticks), missed_cycles=sum(periods)-len(periods),
                retry_cycles=sum(last <= t["stamp"] <= end for t in ticks),
                uncertain_cycles=sum(first <= t["stamp"] < last for t in ticks),
                last_cycle_before_ns=end-ticks[-1]["stamp"], counters=counters, worker=worker, wakes=capture_wakes(ticks),
                retry_worker=retry_worker(extra, last, end), **cut)
