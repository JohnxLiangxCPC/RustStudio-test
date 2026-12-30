"""Join connected capture counters to the mix clock, retaining only relative times."""
import re
import time

from audio_gaps import interrupted_coverage
from lite_loss_split import loss_ranges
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


def windows(samples, cycles, origin, limit, ranges):
    """Use only complete pre-cut intervals, never bridge across a scheduler read."""
    from pipewire_retry_recording import worker_intervals

    def position(ns):
        # First 48 kHz sample at or after the boundary, with no float rounding.
        return (ns*48000+999_999_999)//1_000_000_000-origin

    result = []
    skipped = 0
    for i, (elapsed, _, wait, _) in enumerate(worker_intervals(samples)):
        low, high = samples[i][1], samples[i+1][0]
        start, end = position(low), position(high)
        if not 0 <= start < end <= limit:
            skipped += 1
            continue
        ticks = [t for t in cycles if low <= t["stamp"] < high]
        if any(b["sequence"] <= a["sequence"] for a, b in zip(ticks, ticks[1:])):
            raise ValueError("non-increasing connected sequence")
        edges = [(a, b) for a, b in zip(ticks, ticks[1:]) if b["sequence"] == a["sequence"]+1]
        rises = [sum(b["inputs"][name]-a["inputs"][name] for a, b in edges) for name in NODES]
        lost = [sum(max(0, min(end, b)-max(start, a)) for a, b in ranges[key])
                for key in ("system", "microphone", "both")]
        result.append(dict(start=start, frames=end-start, elapsed_ns=elapsed, wait_ns=wait,
                           edges=len(edges), xruns=rises if edges else None, missing=lost))
    if not result:
        raise ValueError("no complete connected mix intervals")
    return dict(windows=result, skipped=skipped)


def attach_windows(attempts, text, records, observations, readings):
    parts = text.split("Lite finished first attempt.")
    for attempt, part, (graph, points), extra in zip(attempts, parts, observations, readings, strict=True):
        first, last = points[:2]
        cycles = verify(records, first[1], last[0], graph, dict(separate="shared"), sequence=True)
        if cycles["system"] != cycles["microphone"]:
            raise ValueError("expected a common driver")
        _, ranges = loss_ranges(part, interrupted_coverage(part))
        limit = min(attempt["gap_start"], attempt["saved"])
        data = windows([first, *extra, last], cycles["system"], mix_origin(part), limit, ranges)
        for i, key in enumerate(("system", "microphone")):
            connected = attempt["schedule"][key]["phases"]["connected"]
            assigned = sum(w["xruns"][i] for w in data["windows"] if w["edges"])
            if connected["xruns"] is None or assigned > connected["xruns"]:
                raise ValueError("inconsistent connected xrun assignment")
        attempt["connected_mix"] = data
