"""Align the packet return with the exact profiled driver cycle."""
import re

from pipewire_cycles import cycle_reference_ns, native_poll_timing, ticks as frame


def return_bounds(text, source, index, *, paused=None):
    """Bracket two dequeues and the worker's own schedstat reads from one CLI anchor."""
    def read(label, pattern):
        prefix = f"{source} {label}: {index} "
        lines = [s for s in text.splitlines() if s.startswith(prefix)]
        if len(lines) != 1 or not (m := re.fullmatch(pattern, lines[0][len(prefix):])):
            raise ValueError(f"invalid {source} {label} for packet return")
        return tuple(int(x) if x is not None else None for x in m.groups())

    kinds = [kind for kind in ("input", "pause")
             for s in text.splitlines() if s.startswith(f"{source} {kind} return: {index} ")]
    if len(kinds) != 1 or paused is not None and paused != (kinds[0] == "pause"):
        raise ValueError("missing or conflicting packet return")
    a, b, c, d = read(kinds[0]+" return", r"dequeue (-?\d+) to (-?\d+) ns, delivery (-?\d+) to (-?\d+) ns from cycle")
    prior, held, after = read("gap buffer", r"prior (\d+) frames held (\d+) ns, next dequeue (\d+) ns after return")
    producer, hold, send, receive = read("gap handoff", r"prior producer (\d+) ns consumer \d+ ns, "
                                         r"next held (\d+) ns producer (\d+) ns consumer (\d+) ns")
    delay = hold+send+receive
    if a > b or c-a != delay or d-b != delay or not prior:
        raise ValueError("inconsistent packet handoff bounds")
    elapsed = after-producer
    worker = read("gap dispatch", r"unavailable|elapsed (\d+) ns, CPU (\d+) ns, "
                  r"runnable wait (\d+) ns, timeslices (\d+)")
    keys = ("elapsed_ns", "cpu_ns", "wait_ns", "slices")
    stats = dict(zip(keys, worker, strict=True)) if worker[0] is not None else None
    # The worker reads after returning the batch's leases and before dispatch.
    return dict(worker=stats, prior_frames=prior, elapsed=elapsed, dequeue_ns=[a, b], delivery_ns=[c, d],
                prior_dequeue_ns=[a-after-held, b-after-held],
                dispatch_ns=[[a-elapsed, b-elapsed], [c-receive, d-receive]],
                samples_ns=[[a-after, b-elapsed], [a+hold, d-receive]])


def packet_return(text, source, index, end, ticks, *, paused=True):
    """All reported bounds share the same bracket and unrounded cycle origin."""
    bounds = return_bounds(text, source, index, paused=paused)
    stamp, = [t["stamp"] for t in ticks if frame(t["stamp"]) == end]
    offset = cycle_reference_ns(end) - stamp
    a, b = [x+offset for x in bounds["dequeue_ns"]]
    c, d = [x+offset for x in bounds["delivery_ns"]]
    elapsed = bounds["elapsed"]
    poll, = [s for s in text.splitlines() if s.startswith(f"{source} gap poll: {index} ")]
    timing = native_poll_timing(poll, source, index, elapsed)
    callback = None
    if timing and "callback_cycle_ns" in timing:
        low, high = timing["callback_cycle_ns"]
        shift = offset+timing["process_to_dequeue_ns"]
        if (low+shift, high+shift) != (a, b):
            raise ValueError("callback and return clocks disagree")
        if (delta := timing.get("input_to_dequeue_ns")) is not None:
            callback = [a-delta, b-delta]
    stats = bounds["worker"]
    result = dict(callback_ns=callback, dequeue_ns=[a, b], delivery_ns=[c, d], worker=stats)
    if not paused:
        if timing:
            # Only relative durations leave this parser. The raw callback
            # bracket has already been checked against the driver above.
            result["poll"] = {key: timing[key] for key in (
                "until_dequeue_ns", "spa_phases", "intervening_polls", "intervening_ns",
                "before_final_poll_ns", "intervening_work", "route_callbacks") if key in timing}
        # Delivery includes consumer time. Both dispatches precede that step.
        result["dispatch_ns"] = [[x+offset for x in pair] for pair in bounds["dispatch_ns"]]
    return result


def return_signals(records, ticks, end, source, commands, packet):
    """Compare three snapshots to the packet clock without assigning a callback by proximity."""
    from pipewire_retry_recording import FOLLOWER, follower_edges

    i, = [i for i, t in enumerate(ticks) if frame(t["stamp"]) == end]
    lo = max(0, i-1)
    hi = min(len(ticks)-1, i+1)
    window = ticks[lo:hi+1]
    for left, right in zip(window, window[1:]):
        if (left["sequence"]+1 != right["sequence"] or left["duration"] <= 0
                or frame(left["stamp"])+left["duration"] != frame(right["stamp"])):
            raise ValueError("discontinuous return observation")
    first = frame(window[0]["stamp"])
    rows = follower_edges(records, window, first, frame(window[-1]["stamp"]), source)
    by_frame = {k+first: (status, times) for k, status, times in rows}
    origin = ticks[i]["stamp"]
    if commands is not None:
        start = min(a for a, _ in commands[1].values())-origin
        done = max(b for _, b in commands[1].values())-origin
    observations = []
    for j in range(i-1, i+2):
        if not lo <= j <= hi:
            observations.append(None)
            continue
        tick = ticks[j]
        clock = tick["stamp"]-origin
        if FOLLOWER[source] not in tick["inputs"]:
            observations.append(dict(cycle_ns=clock, state="absent"))
            continue
        state, times = by_frame[frame(tick["stamp"])]
        item = dict(cycle_ns=clock, state=state)
        if times is not None:
            offset, wait, work = times
            signal = clock+offset
            item.update(signal_ns=signal, wake_ns=signal+wait, finish_ns=signal+wait+work)
            if commands is not None:
                item["relink"] = "before" if signal < start else "during" if signal < done else "after"
            if packet["callback_ns"] is not None:
                low, high = packet["callback_ns"]
                item["callback_from_signal_ns"] = [low-signal, high-signal]
        observations.append(item)
    return observations
