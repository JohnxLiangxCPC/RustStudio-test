"""Join connected capture counters to the mix clock, retaining only relative times."""
import re
import time

from audio_gaps import interrupted_coverage
from lite_gap_callbacks import gap_callbacks
from lite_loss_split import loss_ranges
from lite_route import RouteTrace
from probe_drivers import verify
from worker_trace_pair import NODES, sample


def sample_connected(handle, delay_ms):
    """Keep the existing phase endpoints. Do not take catch-up samples after a stall."""
    samples = []
    end = time.monotonic_ns() + delay_ms*1_000_000
    due = end - (delay_ms-50)*1_000_000
    while due <= end-25_000_000:
        time.sleep(max(0, due-time.monotonic_ns())/1e9)
        samples.append(sample(handle))
        due = max(due+50_000_000, samples[-1][1]+25_000_000)
    time.sleep(max(0, end-time.monotonic_ns())/1e9)
    return samples


def mix_origin(part):
    """System packet starts include queue correction. Anchor only to the raw graph cycle."""
    _, trace = part.split("Interrupted deliveries: ")
    cycles = re.findall(r"^system last input: cycle ([0-9]{1,20}) starts -?[0-9]+ for [0-9]+ frames, "
                        r"producer [0-9]+ ns$", trace, re.M)
    offsets = re.findall(r"^Interrupted mix clock: (-?[0-9]{1,20}) frames from last system cycle$", trace, re.M)
    if len(cycles) != 1 or len(offsets) != 1:
        raise ValueError("expected a single interrupted mix clock and system cycle")
    origin = int(cycles[0]) + int(offsets[0])
    if not 0 < origin < 2**64 or not 0 < int(cycles[0]) < 2**64:
        raise ValueError("invalid mix clock")
    return origin


def missing(ranges, start, end):
    return [sum(max(0, min(end, b)-max(start, a)) for a, b in ranges[key])
            for key in ("system", "microphone", "both")]


def connected_spans(ranges, limit):
    """Keep exact mix positions before the cut, merging changes in delivery evidence."""
    spans = {"system": [], "microphone": []}
    for name, merged in spans.items():
        for start, end in ranges[name]:
            if not 0 <= start < end or (merged and start < merged[-1][1]):
                raise ValueError("invalid connected loss range")
            if start >= limit:
                break
            if merged and merged[-1][1] == start:
                merged[-1][1] = min(end, limit)
            else:
                merged.append([start, min(end, limit)])
    return spans


def windows(samples, cycles, origin, limit, ranges):
    """Partition consecutive driver edges without assigning a read to either window."""
    from pipewire_retry_recording import worker_intervals

    def position(ns):
        # First 48 kHz sample at or after the boundary, with no float rounding.
        return (ns*48000+999_999_999)//1_000_000_000-origin

    result = []
    # A tick during a schedstat read belongs to neither adjacent window.
    owners = [None]*len(cycles)
    skipped = 0
    for i, (elapsed, _, wait, _) in enumerate(worker_intervals(samples)):
        low, high = samples[i][1], samples[i+1][0]
        start, end = position(low), position(high)
        keep = 0 <= start < end <= limit
        for j, tick in enumerate(cycles):
            if low <= tick["stamp"] < high:
                owners[j] = len(result) if keep else -1
        if not keep:
            skipped += 1
            continue
        result.append(dict(start=start, frames=end-start, elapsed_ns=elapsed, wait_ns=wait,
                           edges=0, xruns=None, missing=missing(ranges, start, end),
                           boundary_overlap=[0, 0, 0]))
    if not result:
        raise ValueError("no complete connected mix intervals")

    groups = {key: dict(edges=0, xruns=[0, 0]) for key in ("within", "boundary", "excluded")}
    events = []
    breaks = 0
    for j, (a, b) in enumerate(zip(cycles, cycles[1:])):
        advance = b["sequence"]-a["sequence"]
        rises = [b["inputs"][name]-a["inputs"][name] for name in NODES]
        if advance <= 0 or a["stamp"] >= b["stamp"] or min(rises) < 0:
            raise ValueError("non-increasing connected sequence, clock or decreasing counter")
        if advance != 1:
            breaks += 1
            continue
        start, end = position(a["stamp"]), position(b["stamp"])
        left, right = owners[j:j+2]
        if -1 in (left, right) or start < 0 or end > limit:
            kind = "excluded"
        elif left is not None and left == right:
            kind = "within"
            window = result[left]
            window["edges"] += 1
            window["xruns"] = [x+y for x, y in zip(window["xruns"] or [0, 0], rises)]
        else:
            kind = "boundary"
        group = groups[kind]
        group["edges"] += 1
        for i, rise in enumerate(rises):
            group["xruns"][i] += rise
        if kind == "excluded":
            continue
        lost = missing(ranges, start, end)
        if any(rises) or any(lost):
            events.append(dict(edge=j, kind=kind, start=start, frames=end-start,
                               xruns=rises, missing=lost))
        if kind == "boundary" and any(rises):
            # Intersect only missing samples. The counter change stays on the
            # driver edge even when its span crosses multiple schedstat reads.
            affected = [*rises, all(rises)]
            for window in result:
                low = max(window["start"], start)
                high = min(window["start"]+window["frames"], end)
                if low < high:
                    for i, count in enumerate(missing(ranges, low, high)):
                        if affected[i]:
                            window["boundary_overlap"][i] += count
    return dict(windows=result, skipped=skipped, groups=groups, events=events, breaks=breaks,
                loss_spans=connected_spans(ranges, limit))


def check_edges(data, schedule):
    for i, key in enumerate(("system", "microphone")):
        connected = schedule[key]["phases"]["connected"]
        groups = data["groups"].values()
        count = sum(g["edges"] for g in groups)
        rises = sum(g["xruns"][i] for g in groups)
        if count != connected["edges"] or (rises if count else None) != connected["xruns"]:
            raise ValueError("inconsistent connected edge or xrun total")


def attach_windows(attempts, text, records, observations, readings):
    parts = text.split("Lite finished first attempt.")
    for attempt, part, (graph, points), extra in zip(attempts, parts, observations, readings, strict=True):
        first, last = points[:2]
        cycles = verify(records, first[1], last[0], graph, dict(separate="shared"), sequence=True)
        if cycles["system"] != cycles["microphone"]:
            raise ValueError("expected a common driver")
        _, ranges = loss_ranges(part, interrupted_coverage(part))
        limit = min(attempt["gap_start"], attempt["saved"])
        samples = [first, *extra, last]
        origin = mix_origin(part)
        data = windows(samples, cycles["system"], origin, limit, ranges)
        # Dropped windows would renumber the scheduler samples.
        if not data["skipped"]:
            route = RouteTrace(records, graph, cycles["system"])
            data["capture_cycles"] = route.capture_cycles(origin)
            data["callbacks"] = {name: gap_callbacks(part, samples, name, spans, route=route)
                                 for name, spans in data["loss_spans"].items()}
            for window, left in zip(data["windows"], samples[:-1], strict=True):
                window["offset_ns"] = left[1] - first[1]
        check_edges(data, attempt["schedule"])
        attempt["connected_mix"] = data
