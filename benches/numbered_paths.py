"""Relate validated numbered deliveries to profiler snapshots and recorder poll windows."""
from full_hd_empty_returns import double_events, waits
from full_hd_schedule import ROUNDING_NS
from numbered_returns import PACKET
from numbered_single import single_window
from numbered_timing import offsets
from pipewire_cycles import cycle_reference_ns


def relative_to_poll(offset, signal_ns, poll):
    """Compare the signal with the shared poll ending in EMPTY, never the final PCM poll."""
    if poll is None:
        return None
    # Each rounded 48 kHz driver stamp may be half a frame off. Subtracting
    # two stamps costs up to one frame, plus rounding to whole nanoseconds.
    center = signal_ns-cycle_reference_ns(-offset)
    error = 2*ROUNDING_NS+1
    lo, hi = poll["exit_ns"]
    duration = poll["wait_ns"]
    if center+error < lo-duration:
        return "before"
    if center-error > hi:
        return "after"
    if hi-duration < center-error and center+error < lo:
        return "inside"
    return "uncertain"


def observations(event, poll):
    """Preserve repeated clock rows in profiler order, including untriggered nodes."""
    if not event or "timing" not in event:
        return None
    groups = {p["offset"]: p["samples"] for p in event["timing"]}
    result = []
    for offset in offsets(event["step"]):
        samples = []
        for row in groups.get(offset, []):
            nodes = {}
            for role, sample in row.items():
                # Only a fresh signal in this cycle can be placed from this row.
                signal = sample["signal_ns"] if sample["signal_state"] == "current" else None
                nodes[role] = dict(state=sample["state"], signal_state=sample["signal_state"],
                                   xruns=sample["xruns"], current_signal_ns=signal,
                                   empty_poll=relative_to_poll(offset, signal, poll) if signal is not None else None)
            samples.append(nodes)
        result.append(dict(offset=offset, samples=samples))
    return result


def gap_paths(tracks, info):
    """One row per raw system gap. Peer waits are comparable, never additive."""
    pairs = {(e["start"], e["frames"]): e for e in double_events(tracks)["events"]}
    events = {e["packet"]: e for e in info["route"].get("events", []) if e["gap"]}
    runs = {s["packet"]: s for s in info["silence"] if "preceding_gap" in s}
    results = []
    for gap, raw in zip(info["source_edges"]["gaps"], tracks["system"]["gaps"], strict=True):
        p = gap["packet"]
        key = gap["start"], gap["frames"]
        if key != (raw["start"], raw["frames"]) or gap["wait_ns"] != raw["wait_ns"]:
            raise ValueError("gap path and raw timing disagree")
        candidates = [g for g in tracks["microphone"]["gaps"] if (g["start"], g["frames"]) == key]
        pair = pairs.get(key)
        poll = pair["poll"] if pair else None
        if pair and (len(candidates) != 1 or gap["shared"] != key[1]):
            raise ValueError("ambiguous paired EMPTY gap")
        event = events.get(p)
        if event and (event["step"] != raw["driver_step"]
                      or poll and event["step"] != 3*PACKET):
            raise ValueError("mismatched return clock")
        run = runs.get(p)
        confirmed = run is not None and run["preceding_gap"]["fully_received"]
        results.append(dict(packet=p, start=key[0], frames=key[1], shared=gap["shared"],
                            rejected=gap["rejected"][1],
                            silent_frames=run["read"]["both"] if confirmed else None,
                            system=waits(raw), microphone=waits(candidates[0]) if len(candidates) == 1 else None,
                            single=single_window(raw, candidates, event),
                            double_clocks=pair["clocks"] if pair else None, empty_poll=poll,
                            xruns=event["delivery"] if event else None,
                            timing=observations(event, poll)))
    return results
