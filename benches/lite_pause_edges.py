"""Locate pause-marked packet pairs on one observed Lite capture clock."""
import re

from pipewire_cycles import ticks as frame
from probe_relink import trace_intervals


def boundary(ticks, before, after, prior, width, driver, source):
    from pipewire_retry_recording import FOLLOWER, match_cycles

    match = match_cycles(ticks, before, after, source)
    span = [t for t in ticks if before <= frame(t["stamp"]) <= after]
    if any(b["sequence"] != a["sequence"]+1 for a, b in zip(span, span[1:])):
        raise ValueError("missing profiler sequence within pause")
    # Neither driver visibility nor a timestamp jump proves that the
    # matching duration reached the mixer. Partition only aligned spans.
    aligned = driver == after-before == prior+width and span[0]["duration"] == prior
    visible = [dict(offset=frame(span[i]["stamp"])-before-prior, frames=span[i]["duration"])
               for i in match["visible"]] if aligned else None
    if aligned and sum(v["frames"] for v in visible)+match["absent_frames"] != width:
        raise ValueError("interior cycle coverage disagrees with pause width")
    node = FOLLOWER[source]
    absent = [i for i, t in enumerate(span[1:-1], 1) if node not in t["inputs"]]
    if visible is not None:
        for item, i in zip(visible, match["visible"], strict=True):
            item["side"] = ("no_absence" if not absent else "before" if i < absent[0]
                            else "after" if i > absent[-1] else "between")
    return dict(prior_frames=prior, raw_frames=width, clock_step=after-before, driver_step=driver,
                prior_period=span[0]["duration"], endpoints=match["endpoints"], xruns=match["xruns"],
                absent_frames=match["absent_frames"], outside=match["outside"], visible=visible)


def link_offsets(ticks, before, after, source, commands):
    """Use the scheduled time of the last pre-gap packet as the local origin."""
    from pipewire_retry_recording import FOLLOWER, command_timing

    unlink, relink = commands
    clock = {frame(t["stamp"]): t for t in ticks}
    origin = clock[before]["stamp"]
    result = {}
    previous = None
    for operation, spans in (("unlink", unlink), ("relink", relink)):
        timing = command_timing(spans, origin)
        if timing["overlap_ns"] or tuple(spans) != tuple(unlink):
            raise ValueError("expected two serial commands in the requested channel order")
        for start, end in spans.values():
            if previous is not None and previous > start:
                raise ValueError("reversed or overlapping link operations")
            previous = end
        result[operation] = timing["offsets_ns"]
    result["next_ns"] = clock[after]["stamp"] - origin
    result["interior_ns"] = [t["stamp"]-origin for c, t in clock.items()
                             if before < c < after and FOLLOWER[source] in t["inputs"]]
    return result


def pause_edge(text, source, report, ticks, records, *, commands=None):
    if report["marked"] > 1:
        raise ValueError("expected at most one pause")
    edges = pause_edges(text, source, report, ticks, records, commands=commands)
    return edges[0] if edges else None


def pause_edges(text, source, report, ticks, records, *, commands=None):
    from pipewire_retry_recording import follower_edges, gap_coverage, native_span

    count = report["gaps"]
    headers = [s for s in text.splitlines() if s.startswith(f"{source} gap trace:")]
    if headers != [f"{source} gap trace: {count} intervals, 0 omitted"] or count > 64:
        raise ValueError(f"incomplete {source} input gap trace")
    clocks = re.findall(rf"^{source} gap cycles: (\d+) to (\d+), missing (\d+) input frames$", text, re.M)
    positions = re.findall(rf"^{source} gap position: (\d+) starts (-?\d+) for (\d+) frames$", text, re.M)
    if len(clocks) != count or len(positions) != count:
        raise ValueError("incomplete packet boundaries")
    _, spans = trace_intervals(text, source, count)
    if commands is not None and len(commands) != 2*report["marked"]:
        raise ValueError("expected two stereo commands for each pause")
    edges = []
    shared = False
    positioned = overlap = 0
    last = None
    for i, (clock, position, timing) in enumerate(zip(clocks, positions, spans, strict=True)):
        before, after, width = map(int, clock)
        index, start, length = map(int, position)
        prior, dequeue, delivery = timing
        if index != i or length != width or not 96 < width <= report["widest"]:
            raise ValueError("inconsistent raw interval")
        native_row, = re.findall(rf"^{source} gap native: {i} packet (\d+) driver (unknown|\d+),", text, re.M)
        packet, step = native_row
        driver = None if step == "unknown" else int(step)
        raw = dict(frames=width, prior=prior, driver=driver, timestamp=prior+width)
        native = native_span(text, i, raw, source)
        if "pause" not in native["reasons"][1]:
            continue
        if last is not None and (before < last or int(packet) <= edges[-1]["packet"]):
            raise ValueError("overlapping pause clocks or disordered packets")
        last = after
        if {"empty_sized", "empty_zero"}.intersection(native["reasons"][1]):
            shared = True
            declaration = native["empty"]
            if declaration["status"] == "positioned":
                positioned += width
                overlap += declaration["overlap"]
        found = boundary(ticks, before, after, prior, width, driver, source)
        found.update(packet=int(packet), start=start, dequeue_ns=dequeue, delivery_ns=delivery, native=native,
                     followers=follower_edges(records, ticks, before, after, source),
                     coverage=gap_coverage(ticks, before, after, raw, source, native["empty"]))
        if commands is not None:
            from lite_pause_return import packet_return, return_signals
            at = 2*len(edges)
            pair = commands[at:at+2]
            if at and max(end for _, end in commands[at-1].values()) > min(start for start, _ in pair[0].values()):
                raise ValueError("overlapping stereo command pairs")
            found["return"] = packet_return(text, source, i, after, ticks)
            found["commands"] = link_offsets(ticks, before, after, source, pair)
            found["signals"] = return_signals(records, ticks, after, source, pair, found["return"])
        edges.append(found)
    if len(edges) != report["marked"] or sum(edge["raw_frames"] for edge in edges) != report["pause_frames"]:
        raise ValueError("copied pause count or width disagrees with native packets")
    if "pause_packets" in report and report["pause_packets"] != [edge["packet"] for edge in edges]:
        raise ValueError("unexpected pause packet sequence")
    expected = dict(positioned=positioned or None, overlap=overlap if positioned else None) if shared else None
    if report.get("pause_empty") != expected:
        raise ValueError("native EMPTY declarations disagree with copied pause overlap")
    return edges
