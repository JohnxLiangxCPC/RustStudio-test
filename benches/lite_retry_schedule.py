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


UPSTREAM = {"system": {"playback": "pw-play", "monitor": "test-output"},
            "microphone": {"source": "tone-mic"}}


def _adjacent(ticks, node, *, absent=None):
    """Only count edges whose two endpoints satisfy the visibility condition."""
    changes = [b["inputs"][node]-a["inputs"][node]
               for a, b in zip(ticks, ticks[1:])
               if b["sequence"] == a["sequence"]+1 and node in a["inputs"] and node in b["inputs"]
               and (absent is None or (absent not in a["inputs"] and absent not in b["inputs"]))]
    return dict(edges=len(changes), xruns=sum(changes) if changes else None)


def route_counters(ticks, middle, key, capture):
    """Compare the same shared-driver ticks, never across the retry boundary."""
    silent = [t for t in middle if capture not in t["inputs"]]
    result = dict(absent_frames=sum(t["duration"] for t in silent))
    for role, node in UPSTREAM[key].items():
        counts = [t["inputs"][node] for t in ticks if node in t["inputs"]]
        if len(counts) < 2 or any(b < a for a, b in zip(counts, counts[1:])):
            raise ValueError(f"missing or decreasing {role} counter")
        visible = sum(node in t["inputs"] for t in middle)
        during = sum(node in t["inputs"] for t in silent)
        result[role] = dict(total_xruns=counts[-1]-counts[0], visible=visible,
                            **_adjacent(middle, node),
                            without_capture=dict(visible=during, **_adjacent(middle, node, absent=capture)))
    return result


def _phases(records, graph, points, labels, interrupted, *, routes=False, trace=None):
    from pipewire_retry_recording import worker_intervals

    phases = worker_intervals(points)
    bounds = [(a[1], b[0]) for a, b in zip(points, points[1:])]
    options = dict(separate="shared", switch=True)
    upstream = tuple(n for route in UPSTREAM.values() for n in route.values()) if routes else ()
    cycles = verify(records, bounds[0][0], bounds[-1][1], graph, options, sequence=True, upstream=upstream)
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
            if label in ("connected", "single", "between", "restored") and (len(counts) < 2 or len(counts) != len(inside)):
                raise ValueError(f"incomplete {label} phase")
            if label in ("unlink", "relink") and len(counts) != len(inside):
                raise ValueError("capture follower disappeared during link change")
            if label in ("disconnected", "transition", "second_transition", "steady") and len(inside) < 2:
                raise ValueError("missing driver cycles during observation")
            # Do not bridge absent observations. An increase over such an
            # edge remains unassigned even if both endpoints are in a phase.
            stages[label] = dict(visible=len(counts), absent=len(inside)-len(counts),
                                 **_adjacent(inside, node))
            if routes and label in ("steady", "transition", "second_transition"):
                stages[label]["route"] = route_counters(ticks, inside, key, node)
        driver = options["drivers"][key]
        result[key] = dict(phases=stages, xruns=driver["xruns"], irregular=driver["other_steps"],
                           skipped_cycles=sum(delta-1 for delta in steps),
                           unassigned=driver["xruns"]-sum(p["xruns"] or 0 for p in stages.values()))
        if trace is not None:
            from lite_pause_edges import pause_edge, pause_edges
            text, inputs, commands = trace
            repeated = "second_transition" in labels
            read = pause_edges if repeated else pause_edge
            result[key]["packet_edges" if repeated else "packet_edge"] = read(
                text, key, inputs[key], ticks, records, commands=commands if key == interrupted else None)
    return result


def _check_pair(observations):
    (first, a), (second, b) = observations
    if (a[-1][1] >= b[0][0] or any(first[name][1] == second[name][1] for name in NODES)
            or first["Dummy-Driver"] != second["Dummy-Driver"]):
        raise ValueError("expected disjoint attempts and fresh capture nodes on one driver")


def pair_schedules(records, observations):
    _check_pair(observations)
    return [capture_phases(records, graph, points) for graph, points in observations]


def access_schedules(records, observations, sources, *, traces=(None, None), repeat=None):
    """Bracket each complete stereo relink separately on the same capture thread."""
    _check_pair(observations)
    if repeat not in (None, "first", "retry", "both"):
        raise ValueError("unknown repeat selection")
    result = []
    for take, (graph, points), source, trace in zip(("first", "retry"), observations, sources, traces, strict=True):
        twice = repeat in (take, "both")
        if len(points) != (6 if twice else 4) or source not in (None, "microphone", "system"):
            raise ValueError("unexpected stereo relink observations")
        if twice:
            if source is None:
                raise ValueError("repeated stereo relinks require a source")
            labels = ("connected", "transition", "between", "second_transition", "restored")
        else:
            labels = ("connected", "transition" if source else "steady", "restored")
        result.append(_phases(records, graph, points, labels, source, routes=True, trace=trace))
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
