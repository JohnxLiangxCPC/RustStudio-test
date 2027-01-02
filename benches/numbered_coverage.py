"""Count verified source positions once across the entire isolated capture."""
import re

from numbered_returns import FRAMES, PACKET

MAX_LABEL_RUNS = 4096


def expand(data):
    """Reject truncated, overlapping or unbounded delivery intervals."""
    runs = data["runs"]
    if (type(data["packets"]) is not int or type(data["verified"]) is not int
            or not 0 < data["verified"] <= data["packets"] <= FRAMES // PACKET
            or not 0 < len(runs) <= MAX_LABEL_RUNS):
        raise ValueError("invalid label run count")
    end = 0
    labels = {}
    for packet, first, count in runs:
        if (not all(type(v) is int for v in (packet, first, count))
                or packet < end or first < 0 or count <= 0
                or packet+count > data["packets"] or first+count*PACKET > FRAMES):
            raise ValueError("invalid label run")
        end = packet+count
        for i in range(count):
            labels[packet+i] = first+i*PACKET
    if len(labels) != data["verified"]:
        raise ValueError("verified labels disagree with coverage")
    return labels


def parse_runs(text, data):
    lines = [s for s in text.splitlines() if s.startswith("system label run")]
    header = re.fullmatch(r"system label runs: (\d+) retained, 0 packets omitted", lines[0] if lines else "")
    if not header or not 0 < int(header[1]) == len(lines)-1 <= MAX_LABEL_RUNS:
        raise ValueError("missing or truncated system label runs")
    runs = []
    for line in lines[1:]:
        match = re.fullmatch(r"system label run: (\d+) (\d+) (\d+)", line)
        if not match:
            raise ValueError("invalid system label row")
        runs.append(list(map(int, match.groups())))
    expand(dict(data, runs=runs))
    return runs


def breaks(labels, total, rejected):
    """Bracket interior unknowns with verified source positions, including reversals."""
    first = next(iter(labels))
    last = next(reversed(labels))
    brackets = []
    previous = first
    for packet, start in labels.items():
        if packet == first:
            continue
        unknown = packet-previous-1
        skip = start-labels[previous]-PACKET
        if unknown or skip:
            brackets.append(dict(before=previous, after=packet, source_skip=skip, unknown=unknown,
                                 rejected=[p for p in range(previous, packet+1) if p in rejected]))
        previous = packet
    return dict(leading_unknown=first, trailing_unknown=total-last-1, brackets=brackets)


def coverage(data, rejected, *, bound_skips=False):
    """Use only after matching all rejected indices to the independent clock trace."""
    labels = expand(data)
    if len(rejected) > 64 or any(type(i) is not int or not 0 <= i < data["packets"] for i in rejected):
        raise ValueError("invalid rejected packet")
    for event in data["events"]:
        packet = event["packet"]
        if packet not in rejected or any(i in rejected for i in (packet-2, packet-1)):
            raise ValueError("inconsistent repeat acceptance")
        expected = [labels.get(i) for i in range(packet-2, packet+2)]
        if packet+1 in rejected:
            expected[-1] = None
        if event["labels"] != expected:
            raise ValueError("event differs from whole-capture labels")

    # One byte per source frame and at most 64 rejected packets. A label
    # seen in multiple rejected packets counts once, even for partial overlaps.
    accepted = bytearray(FRAMES)
    refused = set()
    block = bytes([1])*PACKET
    for i, first in labels.items():
        if i in rejected:
            refused.update(range(first, first+PACKET))
        else:
            accepted[first:first+PACKET] = block

    unseen_rejected = len(rejected-labels.keys())
    unseen_accepted = data["packets"]-len(labels)-unseen_rejected
    absent = sum(not accepted[i] for i in refused)

    # A failed packet can still have some exact paired stereo frames. Their
    # positions are unknown, but only agreeing pairs could fill a source hole.
    possible = dict(accepted=PACKET*unseen_accepted, rejected=PACKET*unseen_rejected)
    evidence = {}
    if "channels" in data:
        from numbered_channels import failures
        possible = dict(accepted=0, rejected=0)
        for row, _ in failures(data, labels):
            key = "rejected" if row["packet"] in rejected else "accepted"
            possible[key] += row["paired"]-row["disagree"]
        evidence["unverified_stereo_frames"] = possible

    def bounds(absent):
        return [max(0, absent-possible["accepted"]), absent]

    events = []
    for event in data["events"]:
        packet = event["packet"]
        label = labels.get(packet)
        missing = None if label is None else bounds(accepted.count(0, label, label+PACKET))
        events.append(dict(packet=packet, absent_from_accepted=missing))
    # Restrict interior holes to the span of known accepted labels. Neither
    # leading silence nor the unplayed tail provides a source boundary.
    distinct = accepted.count(1)
    interior = None
    if distinct:
        first = accepted.index(1)
        end = accepted.rindex(1)+1
        holes = end-first-distinct
        inside = sum(first <= i < end and not accepted[i] for i in refused)
        interior = dict(span=end-first, absent_from_accepted=bounds(holes),
                        absent_from_all=[max(0, holes-inside-sum(possible.values())),
                                         holes-inside])
    boundaries = breaks(labels, data["packets"], rejected)
    if bound_skips:
        for row in boundaries["brackets"]:
            if row["source_skip"] <= 0 or row["rejected"]:
                continue
            start = labels[row["before"]]+PACKET
            stop = labels[row["after"]]
            # An earlier or later accepted packet may cover some of this skip.
            row["absent_from_accepted"] = bounds(accepted.count(0, start, stop))
    verified_accepted = len(labels)-(len(rejected)-unseen_rejected)
    return dict(**evidence, unknown_packets=dict(accepted=unseen_accepted, rejected=unseen_rejected),
                boundaries=boundaries,
                interior=interior, duplicate_accepted=verified_accepted*PACKET-distinct,
                distinct_accepted=distinct, distinct_rejected=len(refused),
                rejected_absent_from_accepted=bounds(absent), repeats=events)
