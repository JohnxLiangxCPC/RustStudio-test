"""Match private numbered playback to repeats without exposing source offsets."""
from collections import Counter

from numbered_channels import classify
from numbered_coverage import coverage, expand
from numbered_return_report import signal
from numbered_returns import PACKET, parse_labels


def order(labels):
    """Classify only complete four-packet brackets, except for exact copies."""
    _, returned, refused, _ = labels
    if returned is not None and returned == refused:
        return "same"
    if None in labels:
        return "unknown"
    steps = signal(labels)["steps"]
    if steps == [PACKET, PACKET, PACKET]:
        return "in_order"
    if steps == [2*PACKET, -PACKET, 2*PACKET]:
        return "reversed"
    return "other"


def source_steps(data, track):
    """Compare only successive accepted deliveries with two complete labels."""
    labels = expand(data)
    rejected = track["rejected"]
    steps = {}
    for edge in track.get("gaps", []):
        p = edge["packet_index"]
        if not 0 < p < data["packets"] or p in steps:
            raise ValueError("invalid numbered gap position")
        if p in rejected or p-1 in rejected:
            step = "rejected"
        elif p not in labels or p-1 not in labels:
            step = "unknown"
        else:
            skipped = labels[p]-labels[p-1]-PACKET
            if skipped == 0:
                step = "continuous"
            elif skipped == edge["frames"]:
                step = "equal_gap"
            else:
                step = "overlap" if skipped < 0 else "other_skip"
        steps[p] = step
    return steps


def zero_returns(text, track, packets, bad):
    """Count consecutive accepted all-zero deliveries without crossing another gap."""
    import re
    from pipewire_retry_recording import native_span

    edges = track.get("gaps", [])
    rejected = track["rejected"]
    returns = {e["packet_index"] for e in edges}
    native = [line for line in text.splitlines() if line.startswith("system gap native:")]
    if len(native) != min(64, len(edges)):
        raise ValueError("incomplete native return history")
    groups = {}
    for i, edge in enumerate(edges):
        p = edge["packet_index"]
        if p in rejected or bad.get(p) != "both_zero":
            continue
        empty = "unavailable"
        if i < len(native):
            match = re.match(rf"system gap native: {i} packet {p} driver (unknown|\d+), ", native[i])
            if not match:
                raise ValueError("native all-zero return moved")
            step = None if match[1] == "unknown" else int(match[1])
            raw = dict(driver=step, prior=PACKET, frames=edge["frames"])
            item = native_span(native[i], i, raw, "system")
            reasons = item["reasons"][1]
            if "empty_sized" in reasons and "empty_zero" in reasons:
                empty = "both"
            elif "empty_sized" in reasons:
                empty = "sized"
            elif "empty_zero" in reasons:
                empty = "zero_size"
            else:
                empty = "none"
        end = p+1
        while (end < packets and end not in returns and end not in rejected
               and bad.get(end) == "both_zero"):
            end += 1
        if end == packets:
            following = "end"
        elif end in returns:
            following = "gap"
        elif end in rejected:
            following = "rejected"
        else:
            following = "unverified" if end in bad else "verified"
        row = groups.setdefault((empty, following), dict(empty=empty, following=following,
                                                        returns=0, packets=0, longest=0))
        row["returns"] += 1
        row["packets"] += end-p
        row["longest"] = max(row["longest"], end-p)
    return list(groups.values())


def attach(text, sizes, track):
    events = track["events"]
    if events is None:
        raise ValueError("numbered repeats need complete fixed-size rejections")
    data = parse_labels(text, sizes)
    if "runs" not in data or "channels" not in data:
        raise ValueError("missing numbered coverage or channel history")
    if list(events) != [event["packet"] for event in data["events"]]:
        raise ValueError("repeat order disagrees with numbered playback")
    history = coverage(data, track["rejected"])
    by_order = Counter()
    pending = {}
    for sample, repeat in zip(data["events"], history["repeats"], strict=True):
        packet, labels = sample["packet"], sample["labels"]
        kind = order(labels)
        by_order[kind] += 1
        # A labelled refusal may have been supplied earlier or later. Keep
        # whole-take bounds separate from local four-packet ordering.
        item = signal(labels)
        pending[packet] = dict(order=kind, steps=item["steps"], next_labels=item["next_labels"],
                               absent=repeat["absent_from_accepted"])
    # The profiler can still use the original events if a later bracket fails.
    steps = source_steps(data, track)
    bad = {row["packet"]: classify(row) for row in data["channels"]}
    zeros = zero_returns(text, track, data["packets"], bad)
    for edge in track.get("gaps", []):
        p = edge["packet_index"]
        edge["source_step"] = steps[p]
        if steps[p] == "unknown":
            edge["source_channels"] = (bad.get(p-1, "verified"), bad.get(p, "verified"))
    for packet, result in pending.items():
        events[packet]["source"] = result
    return dict(verified=data["verified"], packets=data["packets"], orders=dict(by_order),
                runs=len(data["runs"]), zero_returns=zeros, unverified=dict(Counter(bad.values())),
                unknown=history["unknown_packets"], distinct_rejected=history["distinct_rejected"],
                absent=history["rejected_absent_from_accepted"])
