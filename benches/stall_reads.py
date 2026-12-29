"""Time raw packet arrivals for shared loss outside each input's forward gaps."""

from collections import Counter
import re

from stall_profile import shared_frames


def intersections(output, name, scope="probe"):
    packets, = re.findall(rf"^{name} input: (\d+) packets,", output, re.M)
    if scope not in ("probe", "pulse"):
        raise ValueError("invalid read scope")
    lines = [line for line in output.splitlines() if line.startswith(f"{name} {scope} match")]
    if not lines or lines[0] != f"{name} {scope} matches: {len(lines)-1} intersections" or len(lines) > 257:
        raise ValueError("incomplete probe intersections")
    pattern = re.compile(
        rf"{name} {scope} match: (\d+) for (\d+) frames, packet (\d+) (accepted|rejected), "
        r"(\d+) expired, (\d+) hole, (\d+) pending, due (-?\d+) ns, "
        r"dequeue (-?\d+) ns, dispatch (-?\d+) ns, delivery (-?\d+) ns from read"
        r"(?:, refresh [a-z_]+(?:, iteration [a-z_]+ -?\d+ to -?\d+ ns from read)?)?")
    previous = None
    for line in lines[1:]:
        match = pattern.fullmatch(line)
        if not match:
            raise ValueError("invalid probe intersection")
        start, length, packet = map(int, match.group(1, 2, 3))
        expired, hole, pending, due, dq, dispatch, delivery = map(int, match.group(5, 6, 7, 8, 9, 10, 11))
        end = start + length
        if not (0 < length <= 480 - start % 480 and end <= 144000 and packet < int(packets)
                and expired + hole + pending == length and -(2**63) <= due <= 0
                and -(2**63) <= dq <= dispatch <= delivery < 2**63):
            raise ValueError("invalid probe bounds")
        # Refer all observations of this packet back to the same playout epoch.
        base = start // 480 * 10_000_000 - due
        signature = (match[4], base + dq, base + dispatch, base + delivery)
        if previous:
            last, stop, prior, read = previous
            if packet < last or (packet == last and (start < stop or signature != prior or base < read)):
                raise ValueError("inconsistent repeated packet")
        previous = packet, end, signature, base
        yield start, end, packet, match[4], expired, hole, due, dq, dispatch, delivery


def stage(status, dq, dispatch, delivery, at):
    if status == "rejected":
        return status
    if at in (dq, dispatch, delivery):
        return "boundary"
    if at < dq:
        return "before_dequeue"
    if at < dispatch:
        return "before_dispatch"
    if at < delivery:
        return "before_delivery"
    return "delivered"


def attribute(output, name, mixed, track, scope="probe"):
    outside = mixed.copy()
    for edge in track["edges"]:
        start = edge["start"]
        outside.difference_update(range(max(0, start), min(144000, start + edge["frames"])))
    if len(outside) != track["shared"]["unmatched"]:
        raise ValueError("unexpected residual count")
    owners = {}
    for row in intersections(output, name, scope):
        for pos in range(*row[:2]):
            if pos in outside:
                owners[pos] = None if pos in owners else row
    due_counts, read_counts, losses = Counter(), Counter(), Counter()
    examples = []
    previous = None
    for pos in sorted(outside):
        row = owners.get(pos)
        if row is None:
            key = "ambiguous" if pos in owners else "unobserved"
            read_counts[key] += 1
            due_counts[key] += 1
            previous = None
            continue
        start, _, packet, status, expired, hole, due, dq, dispatch, delivery = row
        kind = "expired" if pos < start + expired else "hole" if pos < start + expired + hole else "pending"
        losses[kind] += 1
        due_counts[stage(status, dq, dispatch, delivery, due)] += 1
        read_counts[stage(status, dq, dispatch, delivery, 0)] += 1
        if previous == (pos - 1, row, kind):
            examples[-1]["frames"] += 1
        elif len(examples) < 4:
            examples.append(dict(start=pos, frames=1, packet=packet, status=status, kind=kind,
                                 due_ns=due, dequeue_ns=dq, dispatch_ns=dispatch, delivery_ns=delivery))
        else:
            continue
        previous = pos, row, kind
    return dict(at_due=dict(due_counts), at_read=dict(read_counts), unique_loss=dict(losses), examples=examples)


def annotate(output, row):
    mixed = shared_frames(output)
    for name in ("system", "microphone"):
        track = row[name]
        scope = "pulse" if row.get("event") == "pulses" else "probe"
        track["residual"] = attribute(output, name, mixed, track, scope)
