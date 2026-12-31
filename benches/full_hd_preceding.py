"""Compare the last packet before each loss with its own driver and follower timestamps."""
from collections import Counter
import re

from lite_pause_return import return_bounds
from pipewire_cycles import cycle_reference_ns, ticks
from recording_xruns import NODES, gap_history, observe_wake, profile_cycles


def preceding_edges(text, name, count):
    prefix = f"{name} gap predecessor: "
    rows = [line for line in text.splitlines() if line.startswith(prefix)]
    if len(rows) != count:
        raise ValueError("missing preceding packet timing")
    for i, line in enumerate(rows):
        if line == f"{prefix}{i} none":
            yield None
            continue
        match = re.fullmatch(rf"{prefix}{i} after (\d+) frames offset (-?\d+), cycle (-?\d+), "
                             r"dequeue (\d+) ns, runnable wait (?:unavailable|(\d+) ns), "
                             r"delivery (\d+) ns, driver (?:unknown|(\d+))", line)
        if not match:
            raise ValueError("invalid preceding packet timing")
        values = [None if v is None else int(v) for v in match.groups()]
        if not values[0] or any(v is not None and abs(v) >= 2**64 for v in values):
            raise ValueError("invalid preceding packet value")
        yield dict(zip(("frames", "offset", "cycle", "dequeue_ns", "wait_ns", "delivery_ns", "driver"),
                       values, strict=True))


def notification(rows, samples, index, period):
    """Use a qualified current signal or an unambiguous delayed snapshot."""
    stamp = rows[index]["stamp"]
    candidates = []
    for i, state in ((index, "current"), (index+1, "previous")):
        if i >= len(rows):
            continue
        sample = samples[i]
        if sample["signal_state"] != state:
            continue
        offset = rows[i]["stamp"] + sample["signal_ns"] - stamp
        if (0 <= offset and offset*48000 < period*10**9 and index+1 < len(rows)
                and stamp+offset < rows[index+1]["stamp"]):
            candidates.append(dict(snapshot=state, signal_ns=offset, wake_ns=sample["wake_ns"]))
    return candidates[0] if len(candidates) == 1 else None


def paired_wait_line(label, edges, track):
    counts = Counter()
    for gap, edge in zip(track["gaps"], edges, strict=True):
        period = gap["prior_frames"]
        after = gap["dispatch"]["waited_period"]
        if (not period or not edge or edge["offset"] or edge["wait_ns"] is None or after is None
                or not edge["frames"] == edge["cycle"] == edge["driver"] == period):
            continue
        counts[edge["wait_ns"]*48000 >= period*10**9, after] += 1
    if counts and any(loss["frames"] for loss in track["losses"]):
        return (f"{label} paired capture waits at {sum(counts.values())} of {len(edges)} raw timestamp gaps. "
                f"Runnable wait reached one packet period before the gap only at {counts[True, False]}, "
                f"on return only at {counts[False, True]}, in both intervals at {counts[True, True]}, "
                f"in neither at {counts[False, False]}.")


def preceding_packets(records, lower, upper, text, tracks):
    """All timestamps are offsets. Never assign a wake from an interior duplicate clock."""
    rows = [r for clock, r in profile_cycles(records) if lower <= r["stamp"] <= upper]
    stamps = [ticks(r["stamp"]) for r in rows]
    counts = Counter(stamps)
    exact = {t: i for i, t in enumerate(stamps) if counts[t] == 1 and ticks(lower) < t < ticks(upper)}
    result = {}
    for name, node in zip(("system", "microphone"), NODES, strict=True):
        gaps = tracks[name]["gaps"]
        pairs, _ = gap_history(text, name)
        edges = list(preceding_edges(text, name, len(gaps)))
        result[name] = edges
        label = "System audio" if name == "system" else "Microphone"
        line = paired_wait_line(label, edges, tracks[name])
        actual = [s for s in text.splitlines() if s.startswith(f"{label} paired capture waits ")]
        if actual != ([line] if line else []):
            raise ValueError("paired capture waits disagree with raw gaps")
        if not gaps:
            continue
        samples = []
        latest = 0
        for i, row in enumerate(rows):
            sample, _, latest = observe_wake(row, rows[i-1] if i else None, node, latest)
            samples.append(sample)
        for k, (gap, edge, pair) in enumerate(zip(gaps, edges, pairs, strict=True)):
            if edge is None:
                continue
            a, b = map(int, pair)
            period = gap["prior_frames"]
            i = exact.get(a)
            if (not i or b not in exact or b-a != period+gap["frames"] or b-a != gap["driver_step"]
                    or stamps[i-1] not in exact or a-stamps[i-1] != period or edge["offset"] != 0
                    or any(v != period for v in (edge["frames"], edge["cycle"], edge["driver"],
                                                 rows[i-1]["duration"], rows[i]["duration"]))):
                continue
            stamp = rows[i]["stamp"]
            clock = cycle_reference_ns(b)
            packet = return_bounds(text, name, k)
            if packet["prior_frames"] != period:
                raise ValueError("preceding packet length mismatch")
            dequeue = [v+clock-stamp for v in packet["prior_dequeue_ns"]]
            read = [v+clock-stamp for v in packet["samples_ns"][0]]
            signal = notification(rows, samples, i, period)
            timing = dict(dequeue_ns=dequeue, read_ns=read, notification=signal)
            if signal and signal["wake_ns"] is not None:
                awake = signal["signal_ns"] + signal["wake_ns"]
                timing["dequeue_minus_awake_ns"] = [v-awake for v in dequeue]
            edge["timing"] = timing
    return result
