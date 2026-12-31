"""Compare two inputs at the same shared mix gap in a Full HD capture report."""
import argparse
import json
from pathlib import Path

INPUTS = ("system", "microphone")


def bounds(order, key):
    value = order.get(key)
    if value is None:
        return None
    if (not isinstance(value, list) or len(value) != 2
            or any(type(t) is not int for t in value) or value[0] > value[1]):
        raise ValueError("invalid timing bounds")
    return value


def compare(a, b):
    """Order closed intervals. Even one shared endpoint leaves order unresolved."""
    if a is None or b is None:
        return None
    if a[1] < b[0]:
        return "before"
    if b[1] < a[0]:
        return "after"
    return "overlap"


def event(gap):
    dispatch = gap["dispatch"]
    order = dispatch.get("order") or {}
    exit_time = bounds(order, "exit_ns")
    dequeue = bounds(order, "dequeue_ns")
    if exit_time and dequeue and (dequeue[0] < exit_time[0]
                                 or dequeue[1]-exit_time[1] != dequeue[0]-exit_time[0]):
        raise ValueError("invalid event-to-dequeue shift")
    signal = order.get("return_input_ns")
    if signal is not None:
        if type(signal) is not int:
            raise ValueError("invalid input signal")
        measured = dispatch["signals"]["returning"]
        if (measured["cycle"] != gap["returning"]
                or exit_time and measured["exit_minus_signal_ns"] != [x-signal for x in exit_time]):
            raise ValueError("signal and event clocks disagree")
        signal = [signal, signal]
    return order.get("scheduled_ns"), signal, exit_time, dequeue


def describe(system, microphone):
    rows = [event(g) for g in (system, microphone)]
    if rows[0][0] != rows[1][0] or type(rows[0][0]) is not int:
        raise ValueError("inconsistent return reference")
    _, signals, exits, dequeues = zip(*rows, strict=True)
    # Use the full range covering both exits. Overlap does not identify a poll.
    span = None
    if all(exits):
        span = [min(t[0] for t in exits), max(t[1] for t in exits)]
    first = None
    if all(dequeues):
        first = [min(t[0] for t in dequeues), min(t[1] for t in dequeues)]
    return dict(start=system["start"], frames=system["frames"],
                system_exit_vs_mic=compare(*exits), system_dequeue_vs_mic=compare(*dequeues),
                signal_vs_exits=[compare(s, span) for s in signals],
                signal_vs_first_dequeue=[compare(s, first) for s in signals])


def summarize(take):
    shared = take["capture"]["both"]
    if type(shared) is not int or shared < 0:
        raise ValueError("invalid shared loss")
    result = dict(shared=shared, unmatched=shared, matched=[])
    if "discontinuity" in take:
        return result
    if take["stage"] != "complete":
        raise ValueError("incomplete capture")

    def candidates(name):
        data = {}
        for gap in take["cycles"][name]["gaps"]:
            width = gap["frames"]
            if (not gap.get("aligned") or gap["shared_frames"] != width or width != gap["prior_frames"]
                    or gap["returning"] != gap["before"]+2 or gap["driver_step"] != width*2
                    or not gap["dispatch"].get("order")):
                continue
            key = gap["start"], width, gap["before"], gap["returning"]
            if key in data:
                raise ValueError("duplicate gap position")
            data[key] = gap
        return data

    system, microphone = map(candidates, INPUTS)
    end = 0
    for key in sorted(system.keys() & microphone.keys()):
        start, width, _, _ = key
        if start < end or width <= 0 or width > result["unmatched"]:
            raise ValueError("inconsistent shared coverage")
        result["matched"].append(describe(system[key], microphone[key]))
        result["unmatched"] -= width
        end = start+width
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path, help="JSON with a takes array")
    args = parser.parse_args()
    reports = json.loads(args.report.read_text(encoding="utf-8"))
    print(json.dumps([summarize(t) for t in reports["takes"]], separators=(",", ":")))


if __name__ == "__main__":
    main()
