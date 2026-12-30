"""Count mixed loss once even when input positions repeat or move backwards."""
from collections import Counter
import re


def attach_native(text, name, rows):
    """Check producer identifiers and keep the skipped span relative to its own gap."""
    from pipewire_retry_recording import native_span
    from probe_relink import trace_intervals

    native = re.findall(rf"^{name} gap native: (\d+) packet (\d+) driver (unknown|\d+),", text, re.M)
    _, spans = trace_intervals(text, name, len(rows))
    for i, (row, fields, span) in enumerate(zip(rows, native, spans, strict=True)):
        index, packet, driver = fields
        if int(index) != i or int(packet) != row["packet_index"]:
            raise ValueError("inconsistent native packet order")
        prior = span[0]
        raw = dict(driver=None if driver == "unknown" else int(driver), frames=row["frames"],
                   prior=prior, timestamp=prior+row["frames"])
        info = native_span(text, i, raw, name)
        reasons = info["reasons"][1]
        if "pause" in reasons:
            raise ValueError("unexpected pause in continuous recording")
        empty = info["empty"]
        if "empty_zero" in reasons and empty["status"] == "none":
            empty = dict(status="zero_size")
        row.update(empty=empty, prior_frames=prior, driver_step=raw["driver"])
    return spans


def loss_coverage(rows, omitted, trace, missing):
    """Partition only mixed loss on the mix clock, independent of scheduler sampling."""
    if not trace or not trace["complete"]:
        return None
    # Each half-open region is delimited by a change in a source interval.
    # Mark overlap separately. Never assign it to one of several candidate packets.
    events = []
    def mark(start, end, key):
        if start < end:
            events.extend(((start, key, 1), (end, key, -1)))

    for span in trace["spans"]:
        start = span["start"]
        mark(start, start+span["frames"], "loss")
    for row in rows:
        start = row["start"]
        end = start+row["frames"]
        mark(start, end, "gap")
        empty = row["empty"]
        if empty["status"] == "positioned":
            left = start+empty["offset"]
            mark(max(start, left), min(end, left+empty["frames"]), "empty")
        elif empty["status"] != "none":
            mark(start, end, "unlocated")
        if row["scope"] == "matched":
            mark(start, end, "rise" if row["xruns"] else "flat")
            if row["wait_ns"] is not None and row["wait_ns"]*48000 >= row["prior_frames"]*1_000_000_000:
                mark(start, end, "long_wait")

    result = Counter()
    active = Counter()
    previous = None
    for pos, key, delta in sorted(events):
        if previous is not None and pos > previous and active["loss"]:
            if active["loss"] != 1:
                raise ValueError("overlapping mixer loss spans")
            length = pos-previous
            gaps = active["gap"]
            if not gaps:
                result["unresolved" if omitted else "outside"] += length
            elif gaps > 1:
                result["multiple"] += length
            else:
                category = "empty" if active["empty"] else "unlocated" if active["unlocated"] else "plain"
                timing = "rise" if active["rise"] else "flat" if active["flat"] else "unmatched"
                result[category+"_"+timing] += length
                if active["long_wait"]:
                    result["long_wait"] += length
        active[key] += delta
        previous = pos
    if sum(n for key, n in result.items() if key != "long_wait") != missing:
        raise ValueError("mixed loss partition disagrees with report")
    return dict(result)
