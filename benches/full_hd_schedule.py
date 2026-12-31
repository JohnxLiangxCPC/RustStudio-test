"""Bracket private server and capture schedstat charges on the same monotonic clock."""
from lite_paired_schedule import wait_pair
from pipewire_cycles import cycle_reference_ns
from recording_xruns import gap_history

# Each endpoint was rounded to a 48 kHz tick and then back to nanoseconds.
ROUNDING_NS = 10_418


def interval(timeline, lower, upper, start, end, period, error=0):
    if not (lower <= start-error <= start+error < end-error <= end+error <= upper):
        return None
    bounds = timeline.bounds(start-error, start+error, end-error, end+error)
    return dict(pair=wait_pair(bounds, period), **bounds)


def attach(report, timeline, points, text):
    """Never assign a repeated clock's interior samples to individual packets."""
    first, last = points
    lower, upper = first[1], last[0]
    data = timeline.summary((lower, upper))
    # The existing recorder-only samples come from a separate open handle.
    # Cross-check only deltas over fully nested observation intervals.
    inside = data["control"]["inner"]
    if not inside:
        raise ValueError("no paired capture measurements")
    for a, b, delta in zip(first[2], last[2], inside["capture"], strict=True):
        if b-a < delta:
            raise ValueError("paired capture counters exceed recording interval")

    tracks = report.get("cycles") or report.get("packets")
    if not tracks:
        raise ValueError("missing packet evidence")
    blocked = []
    raw = {}
    for name in ("system", "microphone"):
        pairs, _ = gap_history(text, name)
        raw[name] = []
        for (a, b), gap in zip(pairs, tracks[name]["gaps"], strict=True):
            left, right = cycle_reference_ns(int(a)), cycle_reference_ns(int(b))
            raw[name].append(interval(timeline, lower, upper, left, right,
                                      gap["prior_frames"], ROUNDING_NS))
            blocked.append((min(left, right)-ROUNDING_NS, max(left, right)+ROUNDING_NS))
    data["gaps"] = raw
    broken = report.get("discontinuity", {}).get("unaligned")
    if broken is not None:
        repeats = broken["repeat_details"]
        spans = [(lower+w["offset_ns"], lower+w["offset_ns"]+w["span_ns"]) for w in repeats]
        blocked.extend(spans)
        windows = []
        for (left, right), w in zip(spans, repeats, strict=True):
            first_step = w["steps"][0]
            period = first_step["duration"]
            if type(period) is not int or period <= 0:
                raise ValueError("invalid repeated clock duration")
            entry = dict(whole=interval(timeline, lower, upper, left, right, period),
                         initial=interval(timeline, lower, upper, left, left+first_step["elapsed_ns"], period))
            # Fixed controls one window away. Exclude contact with any known
            # gap or repeated span, even if only the peer was affected.
            for label, shift in (("before", -2), ("after", 2)):
                x = left + shift*(right-left)
                y = x + right-left
                entry[label] = None
                if not broken["omitted_windows"] and not any(a <= y and x <= b for a, b in blocked):
                    entry[label] = interval(timeline, lower, upper, x, y, period)
            windows.append(entry)
        data["repeats"] = windows
    report["paired_workers"] = data
