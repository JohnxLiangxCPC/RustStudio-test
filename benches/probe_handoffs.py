"""Relative recorder timings for retained raw gaps. Never store clock origins."""
from native_dispatch import check_samples, handoff, handoff_samples


def summary(gaps):
    short = [(i, d) for i, d in enumerate(gaps) if d["short_wait"]]
    count = sum(d["handoff_reached_period"] for _, d in short)
    unavailable = sum(d["short_wait"] is None for d in gaps)
    result = dict(short=len(short), reached=count, unavailable=unavailable)
    if short:
        index, peak = max(short, key=lambda row: row[1]["handoff_ns"])
        result.update(gap=index, peak_ns=peak["handoff_ns"], consumer_ns=peak["consumer_ns"])
    return result


def verify_summary(text, name, gaps):
    """Check the CLI against the separate per-packet timings in trace order."""
    result = summary(gaps)
    prefix = f"{name} returning packets:"
    line = (f"{prefix} {result['short']} of {len(gaps)} traced gaps with runnable wait below prior duration, "
            f"{result['unavailable']} unavailable")
    if result["short"]:
        line += (f", {result['reached']} of those short waits with handoff at least prior duration, "
                 f"peak dequeue to delivery {result['peak_ns']} ns at gap {result['gap']} "
                 f"including {result['consumer_ns']} ns after dispatch")
    if [s for s in text.splitlines() if s.startswith(prefix)] != ([line] if gaps else []):
        raise ValueError("returning packet summary disagrees with handoff trace")
    return result


def capture(text, name, track):
    events = track["gap_adjustments"]["events"]
    samples = handoff_samples(text, name, len(events))
    rows = []
    for event, (sched, buf, send) in zip(events, zip(*samples, strict=True), strict=True):
        check_samples(sched, None)
        if (not buf or not send or buf["frames"] != event["prior"]
                or max(*buf.values(), *send.values()) >= 2**64):
            raise ValueError("invalid native handoff data")
        durations = handoff(buf, send)
        rows.append(dict(packet=event["packet"], wait_ns=sched and sched["wait_ns"],
                         hold_ns=durations["held"], producer_ns=durations["producer"],
                         consumer_ns=durations["consumer"]))
    gaps = checked(track, rows)
    verify_summary(text, name, gaps)
    return rows


def checked(track, rows):
    events = track["gap_adjustments"]["events"]
    if not isinstance(rows, list) or len(rows) != len(events):
        raise ValueError("incomplete handoff coverage")
    transitions = {e["packet"]: e["wait_ns"] for e in track.get("packet_transitions", {}).get("events", [])}
    fields = {"packet", "hold_ns", "producer_ns", "consumer_ns"}
    result = []
    buckets = dict(below=0, reached=0, unavailable=0)
    for item, edge in zip(rows, events, strict=True):
        if (not isinstance(item, dict) or set(item) != fields | {"wait_ns"}
                or any(type(item[k]) is not int or not 0 <= item[k] < 2**64 for k in fields)
                or item["packet"] != edge["packet"]):
            raise ValueError("invalid saved gap handoff")
        wait = item["wait_ns"]
        if (wait is not None and (type(wait) is not int or not 0 <= wait < 2**64)
                or transitions.get(item["packet"], wait) != wait):
            raise ValueError("inconsistent handoff wait")
        total = item["hold_ns"] + item["producer_ns"] + item["consumer_ns"]
        duration = edge["prior"]*10**9
        short = None if wait is None else wait*48000 < duration
        buckets["unavailable" if short is None else "below" if short else "reached"] += 1
        result.append(dict(short_wait=short, handoff_reached_period=total*48000 >= duration,
                           handoff_ns=total, consumer_ns=item["consumer_ns"]))
    if "runnable_waits" in track:
        all_gaps = track["runnable_waits"]["gap"]
        if any(n > all_gaps[k] for k, n in buckets.items()):
            raise ValueError("handoffs exceed runnable wait totals")
    return result


def repeat_gaps(track):
    """Join validated snapshots to the preceding return, never by timestamp alone."""
    trace = track["gap_adjustments"]
    gaps = {e["packet"]: i for i, e in enumerate(trace["events"])}
    last = max(gaps, default=0)
    snapshots = track["repeated_returns"]["snapshots"]
    transitions = track.get("packet_transitions", {})
    changes = {e["packet"]: e for e in transitions.get("events", [])}
    handoffs = checked(track, track["gap_handoffs"]) if "gap_handoffs" in track else None
    rows = []
    beyond = 0
    for snapshot in snapshots["rows"]:
        packet, size = snapshot["packet"], snapshot["frames"]
        returned = packet-1
        # A switch into the first of the three equal-sized packets is valid.
        entry = changes.get(packet-2)
        if (packet in changes or returned in changes or packet in gaps
                or entry and (entry["after"] != size or entry["clock"] == "rejected")):
            raise ValueError("repeat conflicts with packet boundaries")
        # The next transition identifies the preceding run even when the
        # first packet in the triple did not change size. Never extend a
        # truncated transition inventory past its last known size.
        following = next((e for p, e in changes.items() if p > packet), None)
        if following is not None:
            if following["before"] != size:
                raise ValueError("repeat disagrees with next size change")
        elif changes and not transitions["omitted"] and changes[max(changes)]["after"] != size:
            raise ValueError("repeat disagrees with final packet size")
        if returned not in gaps:
            if returned <= last or not trace["omitted"]:
                raise ValueError("no gap at repeated return")
            beyond += 1
            continue
        i = gaps[returned]
        gap = trace["events"][i]
        if size != gap["prior"] or size != gap["offset"]:
            raise ValueError("repeat disagrees with prior gap length")
        row = dict(packet=packet, returning=returned, frames=size, intact=snapshot["intact"])
        if handoffs is not None:
            row.update(handoffs[i], wait_ns=track["gap_handoffs"][i]["wait_ns"])
        rows.append(row)
    # Snapshots and gaps have independent 64-event limits. Once the repeat
    # inventory fills up, any later returns must also be outside the gap prefix.
    if beyond+snapshots["omitted"] > trace["omitted"]:
        raise ValueError("not enough omitted gaps for repeated returns")
    return dict(rows=rows, beyond_gaps=beyond, omitted=snapshots["omitted"])


def review_handoffs(track):
    rows = track["gap_handoffs"]
    result = summary(checked(track, rows))
    result.update(retained=len(rows), omitted=track["gap_adjustments"]["omitted"])
    if "gap" in result:
        result["packet"] = rows[result["gap"]]["packet"]
    return result
