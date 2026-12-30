"""Locate xrun-associated returns with less than one packet of runnable wait."""
from collections import Counter

from pipewire_cycles import earlier_polls, wait_position


def relative_position(stamp, bounds, duration):
    if stamp is None:
        return "unknown"
    low, high = bounds
    if low > high or duration < 0:
        raise ValueError("invalid final event wait")
    return wait_position(stamp-high, stamp-low, duration, None)["phase"]


def event_timing(row, ticks):
    """Project the wait and the follower into the unrounded return cycle."""
    packet = row["packet"]
    poll = packet.get("poll") or {}
    phases = poll.get("spa_phases")
    if not phases:
        return None
    before, wait, after = (phases[k]["wall_ns"] for k in ("before", "wait", "after"))
    until = poll["until_dequeue_ns"]
    if min(before, wait, after) < 0 or before+wait+after > until:
        raise ValueError("invalid final poll phases")
    start = [n-until+before for n in packet["dequeue_ns"]]
    left, right = row["ticks"]
    dispatch = row["dispatch"]
    first = None
    if dispatch["prior_from_first_ns"] is not None:
        first = ticks[left+1]["stamp"]-ticks[right]["stamp"]
    # A repeated wake may carry two different signal stamps. Keep the
    # unique wake, but never choose a signal by distance to the callback.
    wake = dispatch["wake_ns"]
    signals = {s["signal_ns"] for s, state in zip(row["signals"], row["bracket"], strict=True)
               if state == "inside" and wake is not None and s["wake_ns"] == wake}
    signal = next(iter(signals)) if len(signals) == 1 else None
    prior = poll["intervening_polls"]
    earlier = earlier_polls(poll) if prior else {}
    peer = None
    if prior == 1 and poll.get("route_callbacks") == ["peer_pcm"] and earlier:
        peer = earlier["callback"].get("wait_ns")
    return dict(final_ns=wait, cpu_ns=phases["wait"]["cpu_ns"], after_ns=after,
                start_ns=start, first=relative_position(first, start, wait),
                signal=relative_position(signal, start, wait), wake=relative_position(wake, start, wait),
                intervening=prior, peer_ns=peer, prior_frames=row["prior_frames"],
                runnable_ns=row["wait_ns"], gap_index=row["index"])


def short_waits(rows, ticks):
    """Count packet boundaries, with raw gap duration independent of mixer coverage."""
    classes, first, signals, wakes, earlier = (Counter() for _ in range(5))
    peak = None
    for row in rows:
        if row.get("dispatch", {}).get("wait") != "short":
            continue
        event = event_timing(row, ticks)
        if event is None:
            classes["unknown"] += 1
            continue
        threshold = event["prior_frames"]*1_000_000_000
        classes["long" if event["final_ns"]*48000 >= threshold else "short"] += 1
        first[event["first"]] += 1
        signals[event["signal"]] += 1
        wakes[event["wake"]] += 1
        peer = event["peer_ns"]
        earlier["none" if not event["intervening"] else "other_or_unknown" if peer is None else
                "peer_long" if peer*48000 >= threshold else "peer_short"] += 1
        if peak is None or event["final_ns"] > peak["final_ns"]:
            peak = event
    return dict(final=dict(classes), first=dict(first), signal=dict(signals), wake=dict(wakes),
                earlier=dict(earlier), peak=peak)
