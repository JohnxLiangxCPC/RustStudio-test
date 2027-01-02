"""Reconcile each raw input timestamp with the clock and queue at dequeue."""
import re
from typing import NamedTuple

from numbered_blocks import step, unpack
from numbered_returns import FRAMES, PACKET
from probe_packets import transitions
from recording_xruns import gap_history


class Reading(NamedTuple):
    width: int
    driver: int | None
    cycle: int
    stamp: int
    queued: int
    buffered: int
    latency: int


def readings(text, name, sizes):
    lines = [s for s in text.splitlines() if s.startswith(f"{name} fixture step")]
    header = re.fullmatch(rf"{name} fixture steps: (\d+) runs, 0 packets omitted", lines[0] if lines else "")
    if (not header or not 0 < int(header[1]) == len(lines)-1 <= 512
            or not 0 < sizes["packets"] <= FRAMES//PACKET):
        raise ValueError(f"incomplete {name} timing trace")
    data = []
    for line in lines[1:]:
        row = re.fullmatch(rf"{name} fixture step: (\d+) (128|256) (-|\d+) "
                           r"(-?\d+) (-?\d+) (\d+) (\d+) (-?\d+)", line)
        if not row or not 0 < int(row[1]) <= sizes["packets"]-len(data):
            raise ValueError("invalid timing run")
        item = Reading(int(row[2]), None if row[3] == "-" else int(row[3]), *map(int, row.groups()[3:]))
        if (max(item.driver or 0, abs(item.cycle), abs(item.stamp), item.queued, item.buffered) >= 2**64
                or abs(item.queued+item.buffered+item.latency) >= 2**64
                or not data and (int(row[1]) != 1 or item.driver is not None or item.cycle or item.stamp)):
            raise ValueError("invalid timing bounds or origin")
        data.extend([item]*int(row[1]))
    widths = [d.width for d in data]
    if (len(data), sum(widths), min(widths), max(widths)) != tuple(
            sizes[k] for k in ("packets", "raw", "min_frames", "max_frames")):
        raise ValueError("timing trace disagrees with packet sizes")
    return data


def verify_snapshots(text, name, sizes, changes, data, gaps):
    """Reconcile the regular gap report with the separately compressed all-packet trace."""
    from probe_adjustments import checked, parse

    track = dict(timestamp_gaps=len(gaps), packet_counts=dict(raw=len(data)),
                 packet_sizes=dict(minimum=sizes["min_frames"], maximum=sizes["max_frames"]),
                 packet_transitions=changes)
    track["gap_adjustments"] = parse(text, name, track)
    rows = checked(track)
    if " returning packets:" in text:
        from probe_handoffs import capture
        capture(text, name, track)
    if rows["omitted"]:
        raise ValueError("need complete adjustment windows")
    for event, saved in zip(gaps, rows["events"], strict=True):
        packet = event["packet"]
        before, after = data[packet-1], data[packet]
        fields = ("packet", "prior", "offset", "driver", "cycle", "cycle_extra", "queue", "buffer", "delay")
        if (any(event[k] != saved[k] for k in fields)
                or (before.queued, before.buffered) != (saved["prior_queue"], saved["prior_buffer"])
                or (after.queued, after.buffered) != (saved["next_queue"], saved["next_buffer"])):
            raise ValueError("gap snapshots disagree with packet timing")
    return len(gaps)


def attach_successors(text, name, sizes, pairs, data, gaps, admissions):
    """Keep the next dequeue separate from the two deliveries spanning the hole."""
    from pipewire_cycles import gap_successors, post_gap_packets
    from probe_adjustments import gap_queues

    trace = [(int(a), int(b), edge["offset"]) for (a, b), edge in zip(pairs, gaps, strict=True)]
    report = dict(input_packets=len(data), timestamp_gaps=len(trace),
                  packet_sizes=dict(minimum=sizes["min_frames"], maximum=sizes["max_frames"]))
    buffers = [dict(previous_frames=e["prior"], native=dict(packet=e["packet"], cycle_step=e["cycle"],
                                                            driver_step=e["driver"])) for e in gaps]
    gap_successors(text, name, report, trace, buffers)
    gap_queues(text, name, buffers, {})
    post_gap_packets(text, name, buffers)
    for edge, buffer, admission in zip(gaps, buffers, admissions, strict=True):
        native = buffer["native"]
        p = edge["packet"]
        successor = native["successor"]
        queued = native["queues"]
        if p+1 < len(data):
            current, following = data[p:p+2]
            if (successor["frames"] != current.width or successor["driver_step"] != following.driver
                    or successor["cycle_step"] != following.cycle
                    or successor["timestamp_offset"] != following.stamp-current.width
                    or queued["successor"]["queued_size"] != following.queued
                    or queued["successor"]["buffered_frames"] != following.buffered):
                raise ValueError("successor disagrees with complete packet trace")
        post = native.get("post_gap")
        if post:
            for label, role in (("clock", "returning"), ("successor_clock", "following")):
                if post.get(label, "unknown") == "unknown":
                    continue
                expected = "unavailable" if role not in admission else (
                    "accepted" if admission[role]["accepted"] else "rejected")
                if post[label] != expected:
                    raise ValueError("post-gap clock disagrees with admission")
        edge["dequeues"] = dict(queues=queued, successor=successor, post=post)


def explain(text, name, sizes, track, decisions):
    """Attribute signed differences in the timestamp formula, independently of clock admission."""
    data = readings(text, name, sizes)
    labels = unpack(text, sizes)[1] if name == "system" else None
    changes = transitions(text, name)
    if changes["omitted"] or len(changes["events"]) != sizes["size_changes"]:
        raise ValueError("incomplete packet width events")
    pairs, _ = gap_history(text, name)
    widths, gaps, edges = [], [], []
    for i, (a, b) in enumerate(zip(data, data[1:]), 1):
        queue = a.queued-b.queued
        buffer = a.buffered-b.buffered
        delay = a.latency-b.latency
        offset = b.stamp-a.width
        if b.cycle + queue + buffer + delay != b.stamp:
            raise ValueError("timestamp disagrees with cycle and adjustment steps")
        if a.width != b.width:
            widths.append((i, a.width, b.width, offset))
        source = inside = None
        if labels is not None:
            source = step(labels[i-1][-1], labels[i][0])
            if len(labels[i]) == 2:
                inside = step(*labels[i])
        if (a.width == b.width == b.driver == b.cycle == b.stamp
                and not any((queue, buffer, delay, source, inside))):
            continue
        event = dict(packet=i, prior=a.width, width=b.width, driver=b.driver, cycle=b.cycle,
                     offset=offset, cycle_extra=b.cycle-a.width, queue=queue, buffer=buffer, delay=delay)
        if labels is not None:
            event.update(source_skip=source, inside_skip=inside)
        if offset > 96:
            event["gap"] = len(gaps)
            gaps.append(event)
        edges.append(event)
    if widths != [(c["packet"], c["before"], c["after"], c["offset"]) for c in changes["events"]]:
        raise ValueError("timing trace disagrees with width transitions")
    for edge, gap, decision, pair in zip(gaps, track["gaps"], decisions.get("gap_packets", []), pairs, strict=True):
        if (edge["packet"] != decision["packet"] or edge["cycle"] != int(pair[1])-int(pair[0])
                or edge["driver"] != gap["driver_step"] or edge["prior"] != gap["prior_frames"]
                or edge["offset"] != gap["frames"]):
            raise ValueError("timing trace disagrees with timestamp gaps")
        event = decision["returning"]
        edge.update(wait_ns=gap["wait_ns"], xrun_delta=gap["xrun_delta"],
                    accepted=event["accepted"], late_frames=event["late_frames"])
    result = dict(packets=len(data), edges=edges)
    if " gap queues:" in text or " gap queue:" in text:
        result["verified_snapshots"] = verify_snapshots(text, name, sizes, changes, data, gaps)
        if f"{name} gap successors:" in text:
            attach_successors(text, name, sizes, pairs, data, gaps, decisions.get("gap_packets", []))
    return result
