"""Compare real packet returns with scheduled capture snapshots during steady recording."""
from collections import defaultdict
import re

from audio_gaps import mix_losses
from lite_pause_return import packet_return, return_signals
from pipewire_cycles import ticks as frame
from worker_trace_pair import NODES


def scope(ticks, by_frame, before, end):
    """Never interpolate or choose one of several same-time profiler observations."""
    if before >= end:
        return "nonforward"
    if not by_frame.get(before) or not by_frame.get(end):
        first, last = frame(ticks[0]["stamp"]), frame(ticks[-1]["stamp"])
        return "outside" if before < first or end > last else "unobserved"
    if len(by_frame[before]) != 1 or len(by_frame[end]) != 1:
        return "ambiguous"
    a, b = by_frame[before][0], by_frame[end][0]
    if b+1 == len(ticks):
        return "outside"
    for i in range(a, b+1):
        x, y = ticks[i:i+2]
        if x["sequence"]+1 != y["sequence"]:
            return "skipped"
        if frame(x["stamp"])+x["duration"] != frame(y["stamp"]):
            return "irregular"
    return a, b


def bracket(signal, callback):
    if signal is None or signal["state"] != "ordered" or callback is None:
        return "unknown"
    low, high = callback
    if low > high or signal["wake_ns"] > signal["finish_ns"]:
        raise ValueError("invalid callback or follower bounds")
    if signal["wake_ns"] <= low <= high <= signal["finish_ns"]:
        return "inside"
    if high < signal["wake_ns"] or low > signal["finish_ns"]:
        return "outside"
    return "uncertain"


def summarize(rows):
    complete = [r for r in rows if r["scope"] == "matched"]
    scopes = defaultdict(int)
    for r in rows:
        scopes[r["scope"]] += 1
    result = dict(scopes=dict(scopes))
    for key in ("xruns", "next_xruns", "wait_ns", "mix_overlap"):
        values = [r[key] for r in complete if r[key] is not None]
        result[key] = dict(known=len(values), positive=sum(v > 0 for v in values),
                           maximum=max(values, default=None))
    for i, name in enumerate(("previous", "current", "following")):
        counts = defaultdict(int)
        for r in complete:
            counts[r["bracket"][i]] += 1
        result[name] = dict(counts)
    return result


def track_returns(inputs, text, ticks, records):
    by_frame = defaultdict(list)
    for i, tick in enumerate(ticks):
        by_frame[frame(tick["stamp"])].append(i)
    both, = re.findall(r"^Lite both missing (\d+) frames$", text, re.M)
    lengths = re.findall(r"^(?:system|microphone): \d+/(\d+) aligned frames,", text, re.M)
    if len(lengths) != 2 or lengths[0] != lengths[1]:
        raise ValueError("expected the same mix length on both inputs")
    traces = mix_losses(text, inputs, int(both), int(lengths[0]), check_longest=False, allow_unclassified=True)
    result = {}
    for name, node in zip(("system", "microphone"), NODES, strict=True):
        (count, omitted), = re.findall(rf"^{name} gap trace: (\d+) intervals, (\d+) omitted$", text, re.M)
        count, omitted = int(count), int(omitted)
        total = inputs[name]["gaps"]
        cycles = re.findall(rf"^{name} gap cycles: (\d+) to (\d+), missing (\d+) input frames$", text, re.M)
        positions = re.findall(rf"^{name} gap position: (\d+) starts (-?\d+) for (\d+) frames$", text, re.M)
        if (count+omitted != total or count != min(64, total)
                or len(positions) != count or len(cycles) != count):
            raise ValueError("incomplete steady gap trace")
        rows = []
        for i, (clock, pos) in enumerate(zip(cycles, positions, strict=True)):
            before, end, width = map(int, clock)
            number, start, length = map(int, pos)
            if number != i or length != width or not 96 < width <= inputs[name]["widest"]:
                raise ValueError("invalid steady gap width or index")
            match = scope(ticks, by_frame, before, end)
            row = dict(index=i, start=start, frames=width)
            rows.append(row)
            if isinstance(match, str):
                row["scope"] = match
                continue
            left, right = match
            packet = packet_return(text, name, i, end, ticks, paused=False)
            signals = return_signals(records, ticks, end, name, None, packet)
            a, b, c = (ticks[j]["inputs"][node] for j in (left, right, right+1))
            overlap = None
            if traces and traces[name]["complete"]:
                overlap = sum(max(0, min(start+width, s["start"]+s["frames"])-max(start, s["start"]))
                              for s in traces[name]["spans"])
            row.update(scope="matched", xruns=b-a, next_xruns=c-b, mix_overlap=overlap,
                       wait_ns=packet["worker"]["wait_ns"] if packet["worker"] else None,
                       packet=packet, signals=signals,
                       bracket=[bracket(s, packet["callback_ns"]) for s in signals])
        result[name] = dict(omitted=omitted, summary=summarize(rows), rows=rows)
    return result
