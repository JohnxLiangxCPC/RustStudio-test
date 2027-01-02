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


def empty_coverage(span, width):
    """Compare the native declaration with the raw gap, never with returned PCM."""
    if span is None:
        return "unavailable"
    if span["status"] != "positioned":
        return span["status"]
    if span["offset"] == 0 and span["frames"] == width:
        return "exact"
    if span["overlap"] == width:
        return "extends"
    if not span["overlap"]:
        return "outside"
    if span["trailing"] == 0 and span["offset"] > 0:
        return "suffix"
    return "partial"


def zero_spacing(bracket, width, zeros):
    """The skip excludes the preceding verified packet. Zero PCM has no label."""
    if bracket is None or bracket["rejected"]:
        return "unknown"
    skip = bracket["source_skip"]
    if skip < 0:
        return "overlap"
    if not skip:
        return "continuous"
    if skip == width+zeros:
        return "gap_plus_zeros"
    if skip == width == zeros:
        return "same_width"
    if skip == width:
        return "gap"
    return "zeros" if skip == zeros else "other"


def zero_returns(text, track, packets, bad, boundaries, *, details=None):
    """Count consecutive accepted all-zero deliveries without crossing another gap."""
    import re
    from pipewire_retry_recording import native_span

    edges = track.get("gaps", [])
    rejected = track["rejected"]
    returns = {e["packet_index"] for e in edges}
    native = [line for line in text.splitlines() if line.startswith("system gap native:")]
    if len(native) != min(64, len(edges)):
        raise ValueError("incomplete native return history")
    brackets = {(r["before"], r["after"]): r for r in boundaries["brackets"]}
    groups = {}
    for i, edge in enumerate(edges):
        p = edge["packet_index"]
        if p in rejected or bad.get(p) != "both_zero":
            continue
        span = None
        empty = "unavailable"
        if i < len(native):
            match = re.match(rf"system gap native: {i} packet {p} driver (unknown|\d+), ", native[i])
            if not match:
                raise ValueError("native all-zero return moved")
            step = None if match[1] == "unknown" else int(match[1])
            raw = dict(driver=step, prior=PACKET, frames=edge["frames"])
            item = native_span(native[i], i, raw, "system")
            span = item["empty"]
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
        # Only use an exact bracket. Do not cross a second raw gap,
        # another unverified delivery, or a rejected endpoint.
        bracket = brackets.get((p-1, end)) if following == "verified" else None
        source = zero_spacing(bracket, edge["frames"], (end-p)*PACKET)
        position = empty_coverage(span, edge["frames"])
        if details is not None:
            details[p] = dict(empty=empty, count=end-p, following=following, source=source)
        key = (empty, following, position, source)
        row = groups.setdefault(key, dict(empty=empty, following=following, position=position, source=source,
                                          returns=0, packets=0, longest=0, gap_frames=0,
                                          covered=0 if span and span["status"] == "positioned" else None))
        row["gap_frames"] += edge["frames"]
        if span and span["status"] == "positioned":
            row["covered"] += span["overlap"]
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
    history = coverage(data, track["rejected"], bound_skips=True)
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
    details = {}
    zeros = zero_returns(text, track, data["packets"], bad, history["boundaries"], details=details)
    track["zero_returns"] = details
    skips = {(row["before"], row["after"]): row for row in history["boundaries"]["brackets"]
             if "absent_from_accepted" in row}
    for edge in track.get("gaps", []):
        p = edge["packet_index"]
        edge["source_step"] = steps[p]
        zero = details.get(p, {})
        count = zero.get("count", 0)
        # Only bridge the exact sequence of accepted zero packets up to
        # the next verified return, never a second gap or a rejection.
        bracket = skips.get((p-1, p+count)) if not count or zero["following"] == "verified" else None
        skipped = lower = upper = None
        if bracket:
            skipped = bracket["source_skip"]
            lower, upper = bracket["absent_from_accepted"]
        elif steps[p] == "continuous" or zero.get("source") == "continuous":
            skipped = lower = upper = 0
        edge["source_coverage"] = (steps[p], zero.get("source"), count, skipped, lower, upper)
        if steps[p] == "unknown":
            edge["source_channels"] = (bad.get(p-1, "verified"), bad.get(p, "verified"))
    for packet, result in pending.items():
        events[packet]["source"] = result
    return dict(verified=data["verified"], packets=data["packets"], orders=dict(by_order),
                runs=len(data["runs"]), zero_returns=zeros, unverified=dict(Counter(bad.values())),
                unknown=history["unknown_packets"], distinct_rejected=history["distinct_rejected"],
                absent=history["rejected_absent_from_accepted"])
