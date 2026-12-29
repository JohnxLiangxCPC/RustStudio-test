"""Compare capture node wakes with nearby unchanged counters on the same driver."""
from collections import defaultdict

from native_capture import TRACKS
from native_signals import adjacent
from recording_xruns import NODES, observe_wake, profile_cycles, wake_stats


RADIUS = 4


def track(cycles, node, timeline, runs):
    """Keep changes on their observation cycle even for a previous-cycle signal."""
    spans = timeline["spans"]
    affected = {r["index"] for r in runs if r["status"] == "unique" and r["aligned"] is True}
    # Exclude all raw jumps and the first observation after each return
    # from controls, even if the mixer did not lose a frame.
    excluded = {i for span in spans if span for i in range(span[0]+1, span[1]+2)}
    following = defaultdict(list)
    for i, span in enumerate(spans):
        if span:
            following[span[1]+1].append(i)

    latest = 0
    samples, clean = [], {}
    observed = 0
    for i, cycle in enumerate(cycles):
        prior = cycles[i-1] if i else None
        sample, group, latest = observe_wake(cycle, prior, node, latest)
        samples.append((sample, group))
        if group == "flat" and i not in excluded:
            observed += 1
            if sample["wake_ns"] is not None:
                clean[i] = sample["wake_ns"]

    def neighbor(i, direction):
        for distance in range(1, RADIUS+1):
            j = i + direction * distance
            if not 0 <= j < len(samples) or samples[j][1] == "unpaired":
                break
            if j in clean:
                return [j, clean[j]]
        return None

    events = []
    for change in timeline["changes"]:
        i, owners = change["end"], change["gaps"]
        sample, group = samples[i]
        if (group == "unpaired") != (owners is None) or group == "flat":
            raise ValueError("driver and capture intervals disagree")
        # A timeless counter increase across missing observations cannot
        # be assigned to the final cycle, its signal or nearby controls.
        event = dict(start=change["start"], end=i, delta=change["delta"], relation="unpaired")
        events.append(event)
        if owners is None:
            continue
        candidates = owners or following[i]
        if len(candidates) > 1:
            relation = "ambiguous"
        elif candidates:
            gap, = candidates
            relation = "inside" if owners else "following"
            event.update(gap=gap, mixer_loss=gap in affected)
        else:
            relation = "outside"
        event.update(relation=relation, signal=sample["signal_state"], state=sample["state"],
                     wake_ns=sample["wake_ns"], before=neighbor(i, -1), after=neighbor(i, 1))
    return dict(cycles=len(cycles), signals=adjacent(cycles, samples, spans, affected),
                flat=wake_stats(observed, list(clean.values())), events=events)


def context(records, start, end, outer, capture):
    # Use exactly the same per-driver cycle indices as extended_pressure.
    clocks = defaultdict(list)
    selected = {profile["driver"] for profile in outer["profiles"].values()}
    for clock, cycle in profile_cycles(records):
        if clock in selected and start <= cycle["stamp"] <= end:
            clocks[clock].append(cycle)
    result = {}
    for name, node in zip(TRACKS, NODES, strict=True):
        profile = outer["profiles"][name]
        cycles = clocks[profile["driver"]]
        if len(cycles) != profile["cycles"]:
            raise ValueError("mismatched driver cycle history")
        result[name] = track(cycles, node, outer[name]["counter_timeline"], capture[name])
    return result
