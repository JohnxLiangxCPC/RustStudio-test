"""Bound counter changes at paired EMPTY losses and nearby control intervals."""
import argparse
import json
from pathlib import Path

from full_hd_empty_returns import paired_empty_poll, summarize
from full_hd_schedule import ROUNDING_NS, empty_callback_bounds
from lite_paired_schedule import wait_pair


WORKERS = ("server", "capture")
METRICS = ("cpu_ns", "wait_ns", "slices")


def bounds(sample, period):
    """Missing inner or outer reads stay unknown, including on short controls."""
    if sample is None:
        return None
    for edge in ("inner", "outer"):
        row = sample[edge]
        if row is None:
            continue
        for name in WORKERS:
            if len(row[name]) != 3 or any(type(v) is not int or v < 0 for v in row[name]):
                raise ValueError("invalid scheduling counters")
    if sample["pair"] != wait_pair(sample, period):
        raise ValueError("misclassified paired wait")
    result = {}
    for name in WORKERS:
        result[name] = {}
        for i, key in enumerate(METRICS):
            lo, hi = [sample[k][name][i] if sample[k] is not None else None for k in ("inner", "outer")]
            if lo is not None and hi is not None and hi < lo:
                raise ValueError("inverted scheduling bounds")
            result[name][key] = [lo, hi]
    return result


def compare(center, before, after):
    """A strict difference must hold against both controls for every endpoint choice."""
    result = {}
    for name in WORKERS:
        result[name] = {}
        for key in METRICS:
            verdict = "unknown"
            if center and before and after:
                (lo, hi), (a, b), (c, d) = [x[name][key] for x in (center, before, after)]
                if None not in (lo, b, d) and lo > max(b, d):
                    verdict = "higher"
                elif None not in (hi, a, c) and hi < min(a, c):
                    verdict = "lower"
                elif None not in (lo, hi, a, b, c, d):
                    verdict = "equal" if lo == hi == a == b == c == d else "unresolved"
            result[name][key] = verdict
    return result


def read_boundaries(packet, span_ns, measured, whole):
    """Bound schedstat charges outside the shared part of two staggered windows."""
    if measured is None or not whole or not packet or not packet.get("read"):
        return None
    if type(measured) is not int or measured < 0:
        raise ValueError("invalid worker wait")
    (a, b), (c, d) = packet["samples_ns"]
    if not a <= b < c <= d:
        raise ValueError("unordered worker samples")
    # Times are relative to the rounded returning tick. Require, in order,
    # the driver start, first worker read, driver end and second worker read.
    if a-ROUNDING_NS <= -span_ns:
        return None
    if b+ROUNDING_NS >= 0 or c-ROUNDING_NS <= 0:
        return None
    inner, outer = packet["read"]["capture"]
    if (inner is not None and measured < inner) or (outer is not None and measured > outer):
        raise ValueError("recorder outside read bounds")
    lo, hi = whole["capture"]["wait_ns"]
    if lo is None or hi is None:
        return None
    # Driver delta = prefix + overlap. Recorder delta = overlap + suffix.
    # Both use monotonic counters. The existing upper bound through the
    # latest possible returning tick may further constrain the overlap.
    overlap_max = min(measured, hi, packet.get("through_driver_max_ns", measured))
    if overlap_max < 0 or hi < lo or lo < 0:
        raise ValueError("invalid wait range")
    return dict(first_read_ns=[a-ROUNDING_NS, b+ROUNDING_NS],
                last_read_ns=[c-ROUNDING_NS, d+ROUNDING_NS],
                before_first_read_min_ns=max(0, lo-overlap_max),
                after_driver_min_ns=measured-overlap_max)


def split_wait(total, before, after):
    """Constrain charges on the two sides using the same dequeue endpoints."""
    for lo, hi in (total, before, after):
        if (any(type(v) is not int or v < 0 for v in (lo, hi) if v is not None)
                or None not in (lo, hi) and lo > hi):
            raise ValueError("invalid callback wait bounds")
    if any(None in row for row in (total, before, after)):
        return None

    def tighten(side, other):
        lo = max(side[0], total[0]-other[1])
        hi = min(side[1], total[1]-other[0])
        if lo > hi:
            raise ValueError("inconsistent callback wait partition")
        return [lo, hi]

    first, last = tighten(before, after), tighten(after, before)
    if first[1] == last[1] == 0:
        placement = "none"
    elif first[0] and last[0]:
        placement = "both"
    elif first[0] and not last[1]:
        placement = "before"
    elif last[0] and not first[1]:
        placement = "after"
    else:
        placement = "unresolved"
    return dict(before_ns=first, after_ns=last, placement=placement)


def callback_evidence(gap, packet, repeat=None):
    """Callback time can be reconstructed from older traces, counter samples cannot."""
    offsets = empty_callback_bounds(gap.get("dispatch") or {})
    observed = packet.get("empty_callback") if packet else None
    if observed is not None and (offsets is None or observed["offset_ns"] != offsets):
        raise ValueError("inconsistent EMPTY callback position")
    if offsets is None:
        return None
    result = dict(offset_ns=offsets, waits=None)
    if repeat is not None:
        steps = [step.get("elapsed_ns") for step in repeat["steps"]]
        if (len(steps) < 3 or any(type(v) is not int or v < 0 for v in steps)
                or not steps[0] or steps[1] or not steps[-1] or sum(steps) != repeat["span_ns"]):
            raise ValueError("invalid repeated driver steps")
        # The first positive step ends at the first duplicate timestamp.
        # Only the returning driver tick introduces rounding uncertainty.
        delta = repeat["span_ns"]-steps[0]
        result["from_first_repeat_ns"] = [offsets[0]+delta-ROUNDING_NS, offsets[1]+delta+ROUNDING_NS]
    if observed is None:
        return result
    period = gap["prior_frames"]
    for sample in (packet["dequeue"], observed["before"], observed["after"]):
        if sample is None:
            return result
        if sample["pair"] != wait_pair({
                edge: {n: [0, sample[n][i], 0] for n in WORKERS}
                if all(sample[n][i] is not None for n in WORKERS) else None
                for i, edge in enumerate(("inner", "outer"))}, period):
            raise ValueError("inconsistent callback wait label")
    result["waits"] = {n: split_wait(packet["dequeue"][n], observed["before"][n], observed["after"][n])
                       for n in WORKERS}
    return result


def repeat_charges(event, packet, span, step, initial, whole):
    """Bound wait counter increments from the first repeated tick to local EMPTY."""
    if not (event and event.get("waits") and initial and whole and packet):
        return None
    # Prove driver start < previous dequeue < first duplicate < EMPTY
    # < driver end < returning dequeue, allowing for timestamp rounding.
    a, b = packet["prior_ns"]
    c, d = packet["returning_ns"]
    if not a <= b < c <= d:
        raise ValueError("invalid dequeue order")
    if (a-ROUNDING_NS <= -span or b+ROUNDING_NS >= step-span
            or event["from_first_repeat_ns"][0] <= 0 or event["offset_ns"][1]+ROUNDING_NS >= 0
            or c-ROUNDING_NS <= 0):
        return None
    result = {}
    for worker in WORKERS:
        cut = event["waits"][worker]
        x, y = initial[worker]["wait_ns"]
        u, v = whole[worker]["wait_ns"]
        if not cut or None in (x, y, u, v):
            result[worker] = None
            continue
        # Previous dequeue to callback includes at most the initial
        # driver's charge before the duplicate. The rest of the driver
        # window after the callback is contained in the last dequeue leg.
        first, last = cut["before_ns"]
        lo = max(0, first-y, u-y-cut["after_ns"][1])
        hi = min(last, v-x)
        if lo > hi:
            raise ValueError("inconsistent repeated callback charges")
        result[worker] = [lo, hi]
    return result


def shared_charges(events, charges):
    """Compare two callback entries referenced to the very same driver tick."""
    system, mic = (events[n] for n in ("system", "microphone"))
    if not system or not mic:
        return None
    # The common tick conversion cancels. Keep both independent brackets.
    a, b = system["offset_ns"]
    c, d = mic["offset_ns"]
    first = "system" if b < c else "microphone" if d < a else None
    out = dict(first=first, microphone_minus_system_ns=[c-b, d-a], workers={})
    for worker in WORKERS:
        out["workers"][worker] = None
        left, right = ((charges[n] or {}).get(worker) for n in ("system", "microphone"))
        if left is None or right is None:
            continue
        # Both deltas start at the first duplicate. A counter is monotonic,
        # so the smaller delta is common and their difference falls between
        # callbacks, even when the time brackets overlap.
        if first == "microphone":
            left, right = right, left
        x, y = left
        u, v = right
        if first and x > v:
            raise ValueError("regressing wait between callbacks")
        common = [x if first else min(x, u), min(y, v)]
        gap = [max(0, u-y), v-x] if first else [max(0, u-y, x-v), max(v-x, y-u)]
        out["workers"][worker] = dict(through_first_ns=common, between_ns=gap)
    return out


def repeat_poll(rows, window, period):
    """Place the first duplicated driver timestamp against one shared wait."""
    steps = [step.get("elapsed_ns") for step in window["steps"]]
    if any(x is None for x in steps):
        return None
    if (len(steps) < 3 or any(type(x) is not int or x < 0 for x in steps)
            or not steps[0] or steps[1] or not steps[-1] or sum(steps) != window["span_ns"]):
        raise ValueError("invalid repeated driver steps")
    poll = paired_empty_poll(rows, period)
    if poll is None:
        return None
    # The repeated timestamp and final timestamp are measured in ns.
    # Only the recorder's reference to the latter was rounded to 48 kHz.
    distance = window["span_ns"] - steps[0]
    a, b = poll["exit_ns"]
    lo, hi = a+distance-ROUNDING_NS, b+distance+ROUNDING_NS
    if lo > 0 and hi < poll["wait_ns"]:
        state = "inside"
    elif hi < 0 or lo > poll["wait_ns"]:
        state = "outside"
    else:
        state = "uncertain"
    return dict(poll, exit_from_repeat_ns=[lo, hi], first_repeat=state)


def analyze(take):
    data = summarize(take)
    windows = take.get("discontinuity", {}).get("unaligned", {}).get("repeat_details", [])
    timings = take["paired_workers"].get("repeats", [])
    if len(windows) != len(timings):
        raise ValueError("missing repeated clock measurements")
    tracks = take["cycles" if data["continuous_clock"] else "packets"]
    packets = take["paired_workers"].get("packets")
    callbacks = data["empty_callbacks"] = {}
    for name in ("system", "microphone"):
        gaps = tracks[name]["gaps"]
        reads = packets[name] if packets is not None else [None]*len(gaps)
        events = callbacks[name] = []
        for i, (gap, read) in enumerate(zip(gaps, reads, strict=True)):
            repeat = next((w for w in windows if w["exact"][name] == i), None)
            if repeat and (not repeat["unique"] or repeat["omitted"] or repeat["partial"][name]
                           or repeat["span"] != gap["driver_step"] or repeat["position"] != repeat["span"]
                           or gap["prior_frames"]+gap["frames"] != repeat["span"]):
                repeat = None
            event = callback_evidence(gap, read, repeat)
            if event is not None:
                events.append(dict(gap=i, **event))
    for pair in data["pairs"]:
        if pair["repeat"] is None:
            continue
        w, sample = next((w, s) for w, s in zip(windows, timings, strict=True)
                         if w["exact"] == pair["indices"])
        period = pair["frames"]//2
        if (period <= 0 or w["span"] != 3*period or w["span_ns"] <= 0
                or any(step["duration"] != period for step in w["steps"])):
            raise ValueError("wrong EMPTY period")
        rows = {name: tracks[name]["gaps"][idx] for name, idx in pair["indices"].items()}
        pair["empty_poll"] = repeat_poll(rows, w, period)
        whole = pair["whole"] = bounds(sample["whole"], period)
        first = pair["initial"] = bounds(sample["initial"], period)
        if "packets" in take["paired_workers"]:
            reads = take["paired_workers"]["packets"]
            pair["boundaries"] = {
                name: read_boundaries(reads[name][i], w["span_ns"], pair["waits"][name]["runnable_ns"], whole)
                for name, i in pair["indices"].items()}
            pair["repeat_to_empty_ns"] = {}
            events = {}
            for name, index in pair["indices"].items():
                events[name] = next((z for z in callbacks[name] if z["gap"] == index), None)
                pair["repeat_to_empty_ns"][name] = repeat_charges(
                    events[name], reads[name][index], w["span_ns"], w["steps"][0].get("elapsed_ns"), first, whole)
            pair["callback_order"] = shared_charges(events, pair["repeat_to_empty_ns"])
        if first and whole:
            for worker in WORKERS:
                for key in METRICS:
                    early, _ = first[worker][key]
                    _, total = whole[worker][key]
                    if early is not None and total is not None and early > total:
                        raise ValueError("initial step exceeds full window")
        if ("adjacent" in w) != ("adjacent" in sample):
            raise ValueError("missing adjacent control metadata")
        for kind in ("separated", "adjacent"):
            if kind == "adjacent" and kind not in w:
                continue
            values = sample if kind == "separated" else sample[kind]
            sides = {}
            for side in ("before", "after"):
                if kind == "adjacent":
                    meta = w[kind][side]
                    if meta is not None:
                        start = w["offset_ns"]
                        actual = meta["offset_ns"]
                        expected = start-meta["span_ns"] if side == "before" else start+w["span_ns"]
                        if meta["periods"] != 3 or meta["span_ns"] <= 0 or actual != expected:
                            raise ValueError("nonadjacent control")
                    elif values[side] is not None:
                        raise ValueError("unverified adjacent interval")
                sides[side] = bounds(values[side], period)
            pair[kind] = dict(**sides, change=compare(whole, **sides))
    return data


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    try:
        report = json.loads(args.report.read_bytes())
        print(json.dumps([analyze(take) for take in report["takes"]], indent=2))
    except (OSError, KeyError, ValueError, TypeError) as error:
        parser.error(str(error))
