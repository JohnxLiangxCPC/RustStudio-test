"""Bracket private server and capture schedstat charges on the same monotonic clock."""
from lite_paired_schedule import wait_pair
from lite_pause_return import return_bounds
from pipewire_cycles import cycle_reference_ns, validate_route_callbacks
from recording_xruns import gap_history

# Each endpoint was rounded to a 48 kHz tick and then back to nanoseconds.
ROUNDING_NS = 10_418


def interval(timeline, lower, upper, start, end, period, error=0):
    if not (lower <= start-error <= start+error < end-error <= end+error <= upper):
        return None
    bounds = timeline.bounds(start-error, start+error, end-error, end+error)
    return dict(pair=wait_pair(bounds, period), **bounds)


def empty_callback_bounds(dispatch):
    """Locate a local EMPTY callback relative to the returning driver tick."""
    cb = (dispatch.get("earlier") or {}).get("callback") or {}
    routes, count = cb.get("routes"), cb.get("count")
    polls = dispatch.get("intervening")
    single = polls == count == 1 and routes == ["empty_sized"]
    entry = cb.get("last_route")
    if entry is None and not single:
        return None
    if entry is not None:
        validate_route_callbacks(routes, count)
        local = [i for i, route in enumerate(routes) if route not in ("peer", "peer_pcm", "peer_empty")]
        index, lead = entry.get("index"), entry.get("lead_ns")
        if (type(count) is not int or type(polls) is not int or count > polls
                or not local or type(index) is not int or index != local[-1]
                or type(lead) is not int or not 0 <= lead < 2**32):
            raise ValueError("invalid local callback position")
        if routes[index] != "empty_sized":
            return None
    clock, parts = dispatch.get("callback_cycle_ns"), dispatch.get("poll_ns") or {}
    wall, prefix = cb.get("wall_ns"), cb.get("before_first_ns")
    final = [parts.get(k) for k in ("before", "wait", "after")]
    slack = parts.get("between_polls")
    elapsed = parts.get("intervening")
    if clock is None or None in (wall, prefix, slack, elapsed, *final):
        return None
    low, high = clock
    if (any(type(x) is not int or x < 0 for x in (wall, prefix, slack, elapsed, *final))
            or type(low) is not int or type(high) is not int or low > high
            or wall > elapsed or (count == polls and wall != elapsed) or prefix > wall):
        raise ValueError("inconsistent EMPTY iteration")
    if entry is not None:
        # Only one callback-bearing poll permits subtracting the entire
        # aggregated prefix. Later peer polls can contribute to it too.
        if lead > elapsed + slack - (prefix if count == 1 else 0):
            raise ValueError("local callback outside intervening polls")
        return [t-sum(final)-lead for t in clock]
    # The first callback can be the peer. A local EMPTY callback can be
    # anywhere from there to the end of the same iteration. The loop's
    # non-poll time may lie on either side of that iteration.
    end = high-sum(final)
    first = low-sum(final)-slack-(wall-prefix)
    return [first, end]


def packet_window(timeline, lower, upper, reference, packet, gap):
    """Use the CLI's rounded reference exactly once, even if the driver repeated a stamp."""
    period = gap["prior_frames"]
    worker = packet["worker"]
    if packet["prior_frames"] != period or (worker and worker["wait_ns"]) != gap["wait_ns"]:
        raise ValueError("packet and recorder trace disagree")
    a, b = packet["dequeue_ns"]
    dispatch = gap.get("dispatch", {})
    clock = dispatch.get("callback_cycle_ns")
    if clock is not None:
        parts = dispatch["poll_ns"]
        delay = parts.get("callback_to_dequeue")
        if delay is None:
            delay = parts["first_to_input"] + parts["input_to_dequeue"]
        if [t+delay for t in clock] != [a, b]:
            raise ValueError("callback disagrees with dequeue")
    prior = packet["prior_dequeue_ns"]
    out = dict(prior_ns=prior, returning_ns=[a, b], samples_ns=packet["samples_ns"])

    def compare(left, right):
        x, y, u, v = (reference+t for t in (*left, *right))
        if not lower <= x <= y < u <= v <= upper:
            return None
        bounds = timeline.bounds(x, y, u, v)
        # Retain both workers' wait bounds without duplicating the full series.
        limits = {name: [s[name][1] if s else None for s in (bounds["inner"], bounds["outer"])]
                  for name in ("server", "capture")}
        return dict(pair=wait_pair(bounds, period), **limits)

    out["dequeue"] = compare(prior, [a, b])
    empty = empty_callback_bounds(dispatch)
    if empty is not None:
        out["empty_callback"] = dict(offset_ns=empty, before=compare(prior, empty),
                                     after=compare(empty, [a, b]))
    start, finish = packet["samples_ns"]
    actual = out["read"] = compare(start, finish)
    if actual and worker:
        wait = worker["wait_ns"]
        lo, hi = actual["capture"]
        if (lo is not None and wait < lo) or (hi is not None and wait > hi):
            raise ValueError("worker wait outside paired sample bounds")
        # Upper bound on charges up to the latest possible returning driver
        # timestamp. Only the excess must have posted later, through dispatch.
        head = compare(start, [-ROUNDING_NS, ROUNDING_NS])
        if head and (limit := head["capture"][1]) is not None:
            out["through_driver_max_ns"] = limit
            out["after_driver_min_ns"] = max(0, wait-limit)
    return out


def attach(report, timeline, points, text):
    """Never assign a repeated clock's interior samples to individual packets."""
    first, last = points
    lower, upper = first[1], last[0]
    data = timeline.summary((lower, upper))
    if "driver_deadlines" in report:
        from driver_service import observe, recovery_reads
        data["timer_charges"] = observe(report["driver_deadlines"], timeline, lower, upper)
        data["recovery_reads"] = recovery_reads(report["driver_deadlines"], timeline, lower, upper)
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
    raw, windows = {}, {}
    for name in ("system", "microphone"):
        pairs, _ = gap_history(text, name)
        raw[name], windows[name] = [], []
        for index, ((a, b), gap) in enumerate(zip(pairs, tracks[name]["gaps"], strict=True)):
            left, right = cycle_reference_ns(int(a)), cycle_reference_ns(int(b))
            raw[name].append(interval(timeline, lower, upper, left, right,
                                      gap["prior_frames"], ROUNDING_NS))
            packet = return_bounds(text, name, index)
            windows[name].append(packet_window(timeline, lower, upper, right, packet, gap))
            blocked.append((min(left, right)-ROUNDING_NS, max(left, right)+ROUNDING_NS))
    data["gaps"] = raw
    data["packets"] = windows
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
            if "adjacent" in w:
                entry["adjacent"] = {}
                for label in ("before", "after"):
                    control = w["adjacent"][label]
                    measured = None
                    if control is not None:
                        x = lower+control["offset_ns"]
                        y = x+control["span_ns"]
                        if ((y != left if label == "before" else x != right)
                                or control["periods"]*period != w["span"]):
                            raise ValueError("inconsistent adjacent clock interval")
                        measured = interval(timeline, lower, upper, x, y, period)
                    entry["adjacent"][label] = measured
            windows.append(entry)
        data["repeats"] = windows
    report["paired_workers"] = data
