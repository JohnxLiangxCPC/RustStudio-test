"""Match private numbered playback to repeats without exposing source offsets."""
from collections import Counter

from numbered_coverage import coverage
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
    for packet, result in pending.items():
        events[packet]["source"] = result
    return dict(verified=data["verified"], packets=data["packets"], orders=dict(by_order),
                runs=len(data["runs"]),
                unknown=history["unknown_packets"], distinct_rejected=history["distinct_rejected"],
                absent=history["rejected_absent_from_accepted"])
