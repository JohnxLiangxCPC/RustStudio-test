"""Locate gaps around the test encoder's shutdown without exporting absolute times."""
from worker_trace_pair import NODES

PHASES = ("before", "setup", "sample", "check", "shutdown", "tail")


def classify(bounds, start, end):
    if start > end:
        raise ValueError("backward phase interval")
    for key, (low, high) in bounds.items():
        if low <= start and end < high:
            return key
    return "boundary"


def partition(ticks, points, returns, *, held=False):
    """Keep reads, edges spanning phases and missing observations out of local counts."""
    from pipewire_retry_recording import worker_intervals

    names = ["held" if held and k == "shutdown" else k for k in PHASES]
    stats = worker_intervals(points)
    bounds = dict(zip(names, ((a[1], b[0]) for a, b in zip(points, points[1:])), strict=True))
    worker = {k: dict(elapsed_ns=elapsed, wait_ns=wait)
              for k, (elapsed, cpu, wait, slices) in zip(names, stats, strict=True)}
    rises = {}
    for left, right in zip(ticks, ticks[1:]):
        step = right["sequence"]-left["sequence"]
        if step <= 0 or right["stamp"] < left["stamp"]:
            raise ValueError("unordered capture observations")
        key = classify(bounds, left["stamp"], right["stamp"]) if step == 1 else "skipped"
        for i, node in enumerate(NODES):
            delta = right["inputs"][node]-left["inputs"][node]
            if delta < 0:
                raise ValueError("counter reset within capture phases")
            if delta:
                rises.setdefault(key, [0, 0])[i] += delta

    gaps = {}
    for name, source in returns.items():
        scheduled, dispatch = {}, {}
        for row in source["rows"]:
            key = row["scope"]
            if key == "matched":
                a, b = row["ticks"]
                stamp = ticks[b]["stamp"]
                key = classify(bounds, ticks[a]["stamp"], stamp)
                first, last = row["packet"]["dispatch_ns"]
                location = classify(bounds, stamp+first[0], stamp+last[1])
                dispatch[location] = dispatch.get(location, 0)+1
            count = scheduled.setdefault(key, [0, 0])
            count[0] += 1
            count[1] += row["frames"]
        gaps[name] = dict(scheduled=scheduled, dispatch=dispatch, omitted=source["omitted"])
    return dict(worker=worker, xruns=rises, gaps=gaps)


def observe(records, graph, points, period):
    from probe_drivers import verify

    cycles = verify(records, points[0][1], points[-1][0], graph, dict(separate="shared"),
                    sequence=True, repeated=True)
    ticks = cycles["system"]
    if ticks != cycles["microphone"] or {t["duration"] for t in ticks} != {period}:
        raise ValueError("unexpected driver across capture phases")
    return ticks
