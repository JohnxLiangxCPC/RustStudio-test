from probe_drivers import verify
from worker_trace_pair import NODES


def capture_phases(records, graph, points):
    from pipewire_retry_recording import worker_intervals

    labels = ("connected", "disconnect", "disconnected")
    if len(points) == 8:
        labels = ("connected", "unlink", "single", "relink", "restored", "disconnect", "disconnected")
    elif len(points) == 6:
        labels = ("connected", "unlink", "single", "disconnect", "disconnected")
    elif len(points) != 4:
        raise ValueError("expected worker samples bracketing each link change")
    phases = worker_intervals(points)
    bounds = [(a[1], b[0]) for a, b in zip(points, points[1:])]
    options = dict(separate="shared", switch=True)
    cycles = verify(records, bounds[0][0], bounds[-1][1], graph, options, sequence=True)
    result = dict(worker={name: dict(elapsed_ns=wall, cpu_ns=cpu, wait_ns=wait, slices=slices)
                          for name, (wall, cpu, wait, slices) in zip(labels, phases, strict=True)})
    for key, node in zip(("system", "microphone"), NODES, strict=True):
        ticks = cycles[key]
        steps = [b["sequence"]-a["sequence"] for a, b in zip(ticks, ticks[1:])]
        if any(delta <= 0 for delta in steps):
            raise ValueError("driver sequence reset during one attempt")
        seen = [node in t["inputs"] for t in ticks]
        if not all(seen) and key == "system":
            raise ValueError("system follower disappeared")
        stages = {}
        for label, (start, end) in zip(labels, bounds, strict=True):
            inside = [t for t in ticks if start <= t["stamp"] <= end]
            counts = [t["inputs"][node] for t in inside if node in t["inputs"]]
            if label in ("connected", "single", "restored") and (len(counts) < 2 or len(counts) != len(inside)):
                raise ValueError(f"incomplete {label} phase")
            if label in ("unlink", "relink") and len(counts) != len(inside):
                raise ValueError("capture follower disappeared during link change")
            if label == "disconnected" and len(inside) < 2:
                raise ValueError("missing post-command driver cycles")
            # Do not bridge absent observations. An increase over such an
            # edge remains unassigned even if both endpoints are in a phase.
            edges = [b["inputs"][node]-a["inputs"][node]
                     for a, b in zip(inside, inside[1:])
                     if b["sequence"] == a["sequence"]+1 and node in a["inputs"] and node in b["inputs"]]
            stages[label] = dict(visible=len(counts), absent=len(inside)-len(counts),
                                 edges=len(edges), xruns=sum(edges) if edges else None)
        driver = options["drivers"][key]
        result[key] = dict(phases=stages, xruns=driver["xruns"], irregular=driver["other_steps"],
                           skipped_cycles=sum(delta-1 for delta in steps),
                           unassigned=driver["xruns"]-sum(p["xruns"] or 0 for p in stages.values()))
    return result


def pair_schedules(records, observations):
    (first, a), (second, b) = observations
    if (a[-1][1] >= b[0][0] or any(first[name][1] == second[name][1] for name in NODES)
            or first["Dummy-Driver"] != second["Dummy-Driver"]):
        raise ValueError("expected disjoint attempts and fresh capture nodes on one driver")
    return [capture_phases(records, graph, points) for graph, points in observations]
