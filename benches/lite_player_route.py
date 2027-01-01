"""Correlate Lite packet gaps with the original playback path and driver."""
from pipewire_cycles import ticks
from probe_drivers import INPUTS, verify
from recording_xruns import gap_history
from worker_trace_pair import NODES

ROLES = dict(playback="pw-play", monitor="test-output", source="tone-mic",
             system=NODES[0], microphone=NODES[1], driver=None)
PHASES = ("before", "joining", "playing", "closing", "after")


def correlate(cycles, changes, pairs):
    """Use exact driver tick pairs. Keep unreported or incomplete counters unknown."""
    if len(changes) != 4 or len(cycles) < 2:
        raise ValueError("missing playback boundaries")
    boundaries = [cycles[0]["stamp"], *changes, cycles[-1]["stamp"]]
    if any(a >= b for a, b in zip(boundaries, boundaries[1:])):
        raise ValueError("playback changes outside profile")
    positions = [ticks(c["stamp"]) for c in cycles]
    if (any(a >= b for a, b in zip(positions, positions[1:]))
            or any(b["sequence"] != a["sequence"]+1 for a, b in zip(cycles, cycles[1:]))):
        raise ValueError("incomplete playback cycles")
    by_tick = {stamp: i for i, stamp in enumerate(positions)}
    counters = {}
    for role, node in ROLES.items():
        values = [c["inputs"].get(node) if node else c.get("driver_xruns") for c in cycles]
        known = [v for v in values if v is not None]
        if any(b < a for a, b in zip(known, known[1:])):
            raise ValueError("playback counter reset")
        counters[role] = values

    def delta(a, b):
        return {key: None if None in values[a:b+1] else values[b]-values[a]
                for key, values in counters.items()}

    def match(first, last):
        a, b = by_tick.get(int(first)), by_tick.get(int(last))
        if a is None or b is None or a >= b:
            return None
        phase = "crossing"
        for index, label in enumerate(PHASES):
            if boundaries[index] <= cycles[a]["stamp"] and cycles[b]["stamp"] <= boundaries[index+1]:
                phase = label
                break
        return dict(phase=phase, steps=b-a, xruns=delta(a, b))

    return dict(xruns=delta(0, len(cycles)-1),
                gaps={name: [match(*pair) for pair in pairs[name]] for name in INPUTS})


def observe(text, records, graph, lower, upper, changes, tracks):
    upstream = [node for node in ROLES.values() if node and node not in NODES]
    observed = verify(records, lower, upper, graph, dict(separate="shared"), sequence=True,
                      driver_counts=True, upstream=upstream)
    if observed["system"] != observed["microphone"]:
        raise ValueError("different Lite driver schedules")
    result = correlate(observed["system"], changes, {k: gap_history(text, k)[0] for k in INPUTS})
    for name in INPUTS:
        if result["xruns"][name] != tracks[name]["worker_xruns"]:
            raise ValueError("inconsistent Lite worker xruns")
        for row, gap in zip(result["gaps"][name], tracks[name]["gaps"], strict=True):
            if row and row["xruns"][name] != gap["xrun_delta"]:
                raise ValueError("inconsistent Lite gap xruns")
    return result
