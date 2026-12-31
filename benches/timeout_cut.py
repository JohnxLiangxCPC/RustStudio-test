"""Match a private timeout fixture's link changes to the recorded mix clock."""
from probe_drivers import NODES


def interrupt(handle, service, link, route):
    import time
    from worker_trace_pair import sample

    def pair():
        return sample(handle), sample(service)

    first = pair()
    link(*route, "-d")
    try:
        detached = pair()
        time.sleep(.065)
        held = pair()
    finally:
        link(*route)
    return first, detached, held, pair()


def profile_cut(pairs, ticks, origin, gap, retry_start):
    """Attribute only the common interior of the two schedstat intervals."""
    from pipewire_retry_recording import worker_intervals

    if len(pairs) != 4 or pairs[-1][1][1] >= retry_start:
        raise ValueError("input interruption not isolated from retry")
    if any(a[1] > b[0] for a, b in pairs):
        raise ValueError("overlapping interruption reads")
    capture, service = zip(*pairs, strict=True)
    costs = zip(worker_intervals(capture), worker_intervals(service), strict=True)

    def position(ns):
        return (ns*48000 + 999_999_999)//1_000_000_000 - origin

    def thread(cost, left, right, low, high):
        span, cpu, wait, slices = cost
        return dict(cpu_ns=cpu, runnable_wait_ns=wait, slices=slices, span_ns=span,
                    before_ns=low-left[1], after_ns=right[0]-high,
                    read_uncertainty_ns=left[1]-left[0]+right[1]-right[0])

    def counter(node, window):
        samples = [t["inputs"].get(node) if node else t.get("driver_xruns") for t in window]
        # A counter jump across an absent follower is not a timed edge.
        edges = [b-a for a, b in zip(samples, samples[1:]) if a is not None and b is not None]
        return dict(absent=samples.count(None), edges=len(edges), xruns=sum(edges) if edges else None)

    phases = {}
    for name, left, right, (a, b) in zip(("disconnect", "hold", "restore"), pairs[:-1], pairs[1:],
                                          costs, strict=True):
        low, high = left[1][1], right[0][0]
        if not low < high:
            raise ValueError("empty common interruption window")
        start, end = position(low), position(high)
        overlap = max(0, min(end, gap["start"]+gap["frames"]) - max(start, gap["start"]))
        window = [t for t in ticks if low <= t["stamp"] < high]
        if any(y["sequence"] != x["sequence"]+1 for x, y in zip(window, window[1:])):
            raise ValueError("incomplete interruption cycles")
        phases[name] = dict(start=start, frames=end-start, longest_overlap=overlap, span_ns=high-low,
                            capture=thread(a, left[0], right[0], low, high),
                            service=thread(b, left[1], right[1], low, high),
                            cycles=len(window), driver=counter(None, window),
                            system=counter(NODES[0], window), microphone=counter(NODES[1], window))
    assigned = sum(p["longest_overlap"] for p in phases.values())
    return dict(phases=phases, outside_or_unread=gap["frames"]-assigned,
                before_retry_ns=retry_start-pairs[-1][1][1])


class CutRoute:
    """Match each raw gap to the two packet cycles without assuming continuous visibility."""

    def __init__(self, cycles, origin):
        from pipewire_cycles import ticks
        self.cycles = cycles
        self.origin = origin
        self.indices = {ticks(t["stamp"]): i for i, t in enumerate(cycles)}
        if len(self.indices) != len(cycles):
            raise ValueError("ambiguous input cycle")

    def gap(self, name, before, after):
        from pipewire_retry_recording import match_cycles

        left, right = self.indices.get(before), self.indices.get(after)
        if left is None or right is None or left >= right:
            raise ValueError("missing or reversed interruption boundary")
        interval = self.cycles[left:right+1]
        if any(b["sequence"] != a["sequence"]+1 for a, b in zip(interval, interval[1:])):
            raise ValueError("missing profiler record inside input gap")
        matched = match_cycles(interval, before, after, name)
        # On this slice, 'outside' would only count the two endpoints.
        del matched["outside"]
        return dict(matched, prior_cycle=before-self.origin, return_cycle=after-self.origin)


def native_edges(text, source, trace, cycles, records, origin):
    """Only aligned driver and packet clocks can locate a declared EMPTY interval."""
    import re
    from lite_pause_edges import boundary
    from pipewire_retry_recording import follower_edges, gap_coverage, native_span

    native = re.findall(rf"^{source} gap native: (\d+) packet (\d+) driver (unknown|\d+),", text, re.M)
    lengths = re.findall(rf"^{source} gap buffer: (\d+) prior (\d+) frames ", text, re.M)
    previous = 0
    for i, (item, row, size) in enumerate(zip(trace["gaps"], native, lengths, strict=True)):
        index, packet, step = row
        if int(index) != i or int(size[0]) != i or int(packet) <= previous or not int(size[1]):
            raise ValueError("inconsistent cut packet order")
        previous = int(packet)
        prior = int(size[1])
        route = item["route"]
        before, after = (origin+route[k] for k in ("prior_cycle", "return_cycle"))
        driver = None if step == "unknown" else int(step)
        raw = dict(driver=driver, prior=prior, frames=item["frames"], timestamp=prior+item["frames"])
        info = native_span(text, i, raw, source)
        edge = boundary(cycles, before, after, prior, item["frames"], driver, source)
        item.update(native=info, driver_step=driver, prior_frames=prior, visible_periods=edge["visible"],
                    followers=follower_edges(records, cycles, before, after, source),
                    coverage=gap_coverage(cycles, before, after, raw, source, info["empty"]))


def cut_delivery(output, pairs, points, cycles, origin, loss, records, *, source=None):
    """Use the raw delivery, common schedstat windows and longest verified mixer loss."""
    from lite_gap_callbacks import gap_callbacks

    if source is None:
        source, = loss["inputs"]
    if source not in ("microphone", "system") or source not in loss["inputs"]:
        raise ValueError("expected a measured input route")
    gap = loss["longest"]
    span = (gap["start"], gap["start"]+gap["frames"])
    # Collapse each pair into the full time spent reading both schedstat files.
    # Neither adjacent interval can claim a callback within that bracket.
    samples = [points[0], *((a[0], b[1]) for a, b in pairs), points[-1]]
    names = ("before", "disconnect", "hold", "restore", "after")
    trace = gap_callbacks(output, samples, source, [span], route=CutRoute(cycles, origin))
    native_edges(output.split("Interrupted deliveries: ")[1], source, trace, cycles, records, origin)
    for entry in trace["gaps"]:
        for key in ("callback", "delivery"):
            if entry[key] is not None:
                entry[key] = names[entry[key]]
        entry["return_minus_mix_end"] = entry["start"] + entry["frames"] - span[1]
    return dict(source=source, **trace)
