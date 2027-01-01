"""Recover signed changes to the timestamp formula from a standard PipeWire gap trace."""
import re


def gap_queues(output, name, buffers, known):
    """Validate queue depth for overlapping three-packet windows once per delivery."""
    if not re.search(r"^(system|microphone) gap queue", output, re.M):
        return
    lines = [line for line in output.splitlines() if line.startswith(f"{name} gap queue")]
    header = f"{name} gap queues: {len(buffers)} intervals (available/queued buffers/queued size/resampler frames)"
    if len(lines) != len(buffers)+1 or lines[0] != header:
        raise ValueError(f"incomplete {name} gap queues")
    depths = {}
    fields = ("available", "queued_buffers", "queued_size", "buffered_frames")
    block = r"[0-9]{1,10}/[0-9]{1,10}/[0-9]{1,20}/[0-9]{1,20}"
    for i, (buffer, line) in enumerate(zip(buffers, lines[1:], strict=True)):
        native = buffer["native"]
        row = re.fullmatch(rf"{name} gap queue: {i} prior ({block}), next ({block}), successor ({block}|unavailable)", line)
        if not row or "successor" not in native or (row[3] == "unavailable") != (native["successor"] is None):
            raise ValueError(f"invalid {name} gap queue window")
        window = {}
        for offset, (position, raw) in enumerate(zip(("prior", "next", "successor"), row.groups(), strict=True), -1):
            if raw == "unavailable":
                window[position] = None
                continue
            packet = native["packet"] + offset
            values = tuple(map(int, raw.split("/")))
            if (max(values[:2]) >= 2**32 or max(values[2:]) >= 2**64
                    or depths.setdefault(packet, values) != values
                    or known.setdefault(packet, (values[0], None, None))[0] != values[0]):
                raise ValueError(f"inconsistent {name} queue snapshot for packet {packet}")
            window[position] = dict(zip(fields, values, strict=True))
        native["queues"] = window


def parse(text, name, track):
    """Use the same three-packet queue consistency checks as the profiler."""
    def lines(field):
        return re.findall(rf"^{name} gap {field}: (.*)$", text, re.M)

    headers = lines("trace")
    match = re.fullmatch(r"(\d+) intervals, (\d+) omitted", headers[0]) if len(headers) == 1 else None
    if not match or int(match[1]) > 64:
        raise ValueError("invalid gap adjustment header")
    count, omitted = map(int, match.groups())
    packets = track["packet_counts"]["raw"]
    buffers, known, events = [], {}, []
    last_cycle = None
    for i, (clock, native, hold) in enumerate(zip(lines("cycles"), lines("native"), lines("buffer"), strict=True)):
        pair = re.fullmatch(r"(\d+) to (\d+), missing (\d+) input frames", clock)
        info = re.match(rf"{i} packet (\d+) driver (unknown|\d+), available (\d+) to (\d+), ", native)
        prior = re.fullmatch(rf"{i} prior (\d+) frames held \d+ ns, next dequeue \d+ ns after return", hold)
        if i >= count or not pair or not info or not prior:
            raise ValueError("invalid gap adjustment rows")
        before, after, offset = map(int, pair.groups())
        packet = int(info[1])
        if max(before, after) >= 2**64 or (i and packet == events[-1]["packet"]+1 and before != last_cycle):
            raise ValueError("inconsistent cycle at consecutive gaps")
        last_cycle = after
        for index, available in ((packet-1, int(info[3])), (packet, int(info[4]))):
            if known.setdefault(index, (available, None, None))[0] != available:
                raise ValueError("conflicting available buffers")
        buffers.append(dict(native=dict(packet=packet, successor=True if packet+1 < packets else None)))
        events.append(dict(packet=packet, prior=int(prior[1]), offset=offset, cycle=after-before,
                           driver=None if info[2] == "unknown" else int(info[2])))
    if len(events) != count:
        raise ValueError("missing gap adjustment rows")
    gap_queues(text, name, buffers, known)
    for event, buffer in zip(events, buffers, strict=True):
        queues = buffer["native"]["queues"]
        for side in ("prior", "next"):
            depth = queues[side]
            event[side+"_queue"] = depth["queued_size"]
            event[side+"_buffer"] = depth["buffered_frames"]
    return dict(events=events, omitted=omitted)


def checked(track):
    """Recompute the adjustment from relative observations on every saved review."""
    trace = track["gap_adjustments"]
    total = track.get("timestamp_gaps")
    packets = track["packet_counts"]["raw"]
    sizes = track["packet_sizes"]
    if (not isinstance(trace, dict) or set(trace) != {"events", "omitted"}
            or type(total) is not int or not 0 <= total < packets
            or not isinstance(trace["events"], list) or len(trace["events"]) != min(total, 64)
            or type(trace["omitted"]) is not int or trace["omitted"] != max(0, total-64)):
        raise ValueError("inconsistent gap adjustment counts")
    changes = track.get("packet_transitions", {})
    transitions = {e["packet"]: e for e in changes.get("events", [])}
    fields = {"packet", "prior", "cycle", "offset", "prior_queue", "prior_buffer", "next_queue", "next_buffer"}
    last, depths, result = 0, {}, []
    for item in trace["events"]:
        if (not isinstance(item, dict) or set(item) != fields | {"driver"}
                or any(type(item[k]) is not int or not 0 <= item[k] < 2**64 for k in fields-{"cycle"})
                or type(item["cycle"]) is not int or abs(item["cycle"]) >= 2**64
                or item["driver"] is not None and (type(item["driver"]) is not int or not 0 <= item["driver"] < 2**64)
                or not sizes["minimum"] <= item["prior"] <= sizes["maximum"]
                or not 96 < item["offset"] < 2**64-item["prior"]
                or not last < item["packet"] < packets-trace["omitted"]):
            raise ValueError("invalid saved gap adjustment")
        last = item["packet"]
        if last in transitions:
            change = transitions[last]
            if (change["before"], change["offset"]) != (item["prior"], item["offset"]):
                raise ValueError("gap adjustment disagrees with size change")
        for index, side in ((last-1, "prior"), (last, "next")):
            pair = item[side+"_queue"], item[side+"_buffer"]
            if depths.setdefault(index, pair) != pair:
                raise ValueError("consecutive gaps disagree on queue depth")
        queue = item["prior_queue"]-item["next_queue"]
        buffer = item["prior_buffer"]-item["next_buffer"]
        extra = item["cycle"]-item["prior"]
        result.append(dict(item, queue=queue, buffer=buffer, cycle_extra=extra,
                           delay=item["offset"]-extra-queue-buffer))
    reported = {item["packet"] for item in result}
    if any(e["offset"] > 96 and k not in reported and (not trace["omitted"] or k <= last)
           for k, e in transitions.items()):
        raise ValueError("missing gap at size change")
    return dict(events=result, omitted=trace["omitted"])


def growth(events, changes):
    """Only match an accepted, unmarked reset at the end of an exact series of steps."""
    gaps = {event["packet"]: event for event in events}
    matches = []
    for change in changes:
        first = packet = change["packet"]
        before, after = change["before"], change["after"]
        extra = after-before
        if (extra <= 96 or change["clock"] != "reset" or change["marked"] is not False
                or change["offset"] != extra or change["corrected"] != extra):
            continue
        while first in gaps:
            gap = gaps[first]
            if (gap["prior"], gap["offset"], gap["cycle"], gap["driver"]) != (before, extra, after, after):
                break
            first -= 1
        count = packet-first
        if count:
            matches.append(dict(packet=packet, before=before, after=after, gaps=count, frames=count*extra))
    return matches


def verify_growth(text, name, events, changes):
    """A live fixture has the current CLI. Older saved reports need no advice line."""
    expected = growth(events, changes)
    lines = [s for s in text.splitlines() if s.startswith(f"{name} packet ") and " grew from " in s]
    for line, item in zip(lines, expected, strict=True):
        count = item["gaps"]
        span = "one timestamp gap" if count == 1 else f"{count} consecutive timestamp gaps"
        if line != (f"{name} packet {item['packet']} grew from {item['before']} to {item['after']} frames "
                    "and was accepted with a clock reset. The driver and cycle clocks each advanced "
                    f"{item['after']} frames per step across {span} ending here "
                    f"({item['frames']} frames of timestamp gaps). Compare with a steady PipeWire period."):
            raise ValueError("incorrect packet growth advice")
    return expected
