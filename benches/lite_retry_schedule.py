import re

from probe_drivers import verify
from worker_trace_pair import NODES


def capture_phases(records, graph, points):
    labels = ("connected", "disconnect", "disconnected")
    if len(points) == 8:
        labels = ("connected", "unlink", "single", "relink", "restored", "disconnect", "disconnected")
    elif len(points) == 6:
        labels = ("connected", "unlink", "single", "disconnect", "disconnected")
    elif len(points) != 4:
        raise ValueError("expected worker samples bracketing each link change")
    return _phases(records, graph, points, labels, "microphone")


def _phases(records, graph, points, labels, interrupted):
    from pipewire_retry_recording import worker_intervals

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
        if not all(seen) and key != interrupted:
            raise ValueError(f"{key} follower disappeared")
        stages = {}
        for label, (start, end) in zip(labels, bounds, strict=True):
            inside = [t for t in ticks if start <= t["stamp"] <= end]
            counts = [t["inputs"][node] for t in inside if node in t["inputs"]]
            if label in ("connected", "single", "restored") and (len(counts) < 2 or len(counts) != len(inside)):
                raise ValueError(f"incomplete {label} phase")
            if label in ("unlink", "relink") and len(counts) != len(inside):
                raise ValueError("capture follower disappeared during link change")
            if label in ("disconnected", "transition", "steady") and len(inside) < 2:
                raise ValueError("missing driver cycles during observation")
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


def _check_pair(observations):
    (first, a), (second, b) = observations
    if (a[-1][1] >= b[0][0] or any(first[name][1] == second[name][1] for name in NODES)
            or first["Dummy-Driver"] != second["Dummy-Driver"]):
        raise ValueError("expected disjoint attempts and fresh capture nodes on one driver")


def pair_schedules(records, observations):
    _check_pair(observations)
    return [capture_phases(records, graph, points) for graph, points in observations]


def access_schedules(records, observations, sources):
    """Separate stable phases from the entire stereo relink, including both commands."""
    _check_pair(observations)
    result = []
    for (graph, points), source in zip(observations, sources, strict=True):
        if len(points) != 4 or source not in (None, "microphone", "system"):
            raise ValueError("expected one optional stereo relink per take")
        labels = ("connected", "transition" if source else "steady", "restored")
        result.append(_phases(records, graph, points, labels, source))
    return result


def compare_zero_tail(start, zeros, preceding):
    """Compare decoded weak windows with the bounded, pre-gain zero run."""
    out = {}
    for side, frames in zeros.items():
        if not 0 <= frames <= min(2400, start):
            raise ValueError("invalid zero count before microphone gap")
        ends = preceding.get("microphone_"+side, [])
        # A window touching the start without entering the run is outside.
        full = sum(d+480 <= frames for d in ends)
        partial = sum(d < frames < d+480 for d in ends)
        windows = max(0, start//480 - (start-frames+479)//480)
        out[side] = dict(windows=windows, weak_full=full, weak_partial=partial,
                         weak_outside=len(ends)-full-partial)
    return out


def copied_zeros(part):
    prefix = "Lite copied Before final gap  ·  Microphone"
    rows = [line for line in part.splitlines() if line.startswith(prefix)]
    pattern = (prefix + r"  ·  left (\d+), right (\d+) consecutive zero frames "
               r"\(48 kHz, capped at 2400, before volume\)")
    if len(rows) != 1 or not (match := re.fullmatch(pattern, rows[0])):
        raise ValueError("missing or duplicate pre-gap microphone levels")
    left, right = map(int, match.groups())
    return dict(left=left, right=right)


def pressure_case(pair):
    """Mirror the three placements on the second CPU. Vary nice within each pair."""
    from pipewire_retry_recording import recording_pressure
    if not 1 <= pair <= 6:
        raise ValueError("expected one of six Lite pressure pairs")
    # The CLI benchmark also has two shared/nice-19 rows. Lite already
    # compares worker priorities in successive takes using --low-priority.
    case = recording_pressure(pair if pair <= 3 else pair+2)
    return dict(mode=case["mode"], attempt=case["attempt"])


def pressure_report(row, index):
    mode = row["mode"]
    capture, external = row["capture_cpu"], row["encoder_cpu"]
    progress = row["connected_frames"]
    if (len(progress) != 2 or type(capture) is not int or capture < 0
            or mode not in ("idle", "shared", "separate")):
        raise ValueError("invalid Lite pressure pair")
    if mode == "idle":
        if external is not None or progress != [None, None]:
            raise ValueError("unexpected encoder on idle control")
    elif (type(external) is not int or external < 0 or (capture == external) != (mode == "shared")
          or any(type(n) is not int or n <= 0 for n in progress)):
        raise ValueError("encoder placement or progress mismatch")
    return dict(mode=mode, capture_cpu=capture, encoder_cpu=external, frames=progress[index-1])
