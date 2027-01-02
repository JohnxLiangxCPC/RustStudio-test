"""Check which gaps on a single recording timeline ended in the same native poll."""
from collections import Counter
import re

from fixture_cadence import TRACKS
from fixture_delivery import describe
from fixture_intact_report import summarize
from full_hd_return_order import bounds, compare


def validate(tracks):
    request = None
    for name in TRACKS:
        last = 0
        for gap in tracks[name]["gaps"]:
            d = gap["dispatch"]
            span = d.get("iteration")
            if span is None:
                continue
            a, b, ms = (span[k] for k in ("prior", "returning", "request_ms"))
            count = d.get("intervening")
            if (any(type(t) is not int for t in (a, b, ms, count))
                    or not 0 < a < b < 2**64-1 or a < last or b-a-1 != count
                    or not 0 <= ms < 2**32 or request not in (None, ms)):
                raise ValueError("inconsistent worker iteration span")
            request, last = ms, b
    return request


def attach(text, tracks):
    """The two endpoints are numbered by the worker, not by either input."""
    lines = text.splitlines()
    if not any(line.startswith(f"{name} worker iteration:") for name in TRACKS for line in lines):
        return  # legacy recording
    for name in TRACKS:
        prefix = f"{name} worker iteration:"
        rows = [s for s in lines if s.startswith(prefix)]
        polls = [s for s in lines if s.startswith(f"{name} gap poll:")]
        for index, (gap, line, poll) in enumerate(zip(tracks[name]["gaps"], rows, polls, strict=True)):
            match = re.fullmatch(prefix+rf" {index} (?:unavailable|([0-9]{{1,20}}) to ([0-9]{{1,20}}), "
                                 r"request ([0-9]{1,10}) ms)", line)
            if not match or not poll.startswith(f"{name} gap poll: {index} "):
                raise ValueError("invalid worker iteration index")
            d = gap["dispatch"]
            if match[1] is None:
                d["iteration"] = None
                continue
            a, b, ms = map(int, match.groups())
            if ", poll request " in poll and not poll.endswith(f", poll request {ms} ms"):
                raise ValueError("inconsistent poll request")
            d["iteration"] = dict(prior=a, returning=b, request_ms=ms)
    validate(tracks)


def pair(left, right):
    """Called only for matched gaps at the same mix position and return cycle."""
    dispatches = [g["dispatch"] for g in (left, right)]
    a, b = [d.get("iteration") for d in dispatches]
    if a is None or b is None:
        return dict(state="unknown")
    result = dict(same_prior=a["prior"] == b["prior"])
    if a["returning"] != b["returning"]:
        return dict(state="system_first" if a["returning"] < b["returning"] else "mic_first", **result)
    result["state"] = "same"
    phases = [d.get("poll_ns") or {} for d in dispatches]
    if any("wait" not in p for p in phases):
        return dict(limit="unknown", **result)
    for k in ("before", "wait", "after"):
        x, y = [p[k] for p in phases]
        if type(x) is not int or type(y) is not int or not 0 <= x == y < 2**32:
            raise ValueError("same iteration has different wait phases")
    result["limit"] = "within" if phases[0]["wait"] <= a["request_ms"]*10**6 else "above"
    orders = [d.get("order") or {} for d in dispatches]
    if any(not o for o in orders):
        return result
    if (type(orders[0]["scheduled_ns"]) is not int or orders[0]["scheduled_ns"] != orders[1]["scheduled_ns"]
            or any(orders[0].get(k) != orders[1].get(k) for k in ("prior_driver_ns", "return_driver_ns"))):
        raise ValueError("different driver references")
    exits = [bounds(o, "exit_ns") for o in orders]
    if None in exits:
        return result
    if compare(*exits) != "overlap":
        raise ValueError("disjoint exit clocks for one iteration")
    # Keep each route's own calibration bounds for signal and wake ordering.
    rows = [describe(g) for g in (left, right)]
    result["wakes"] = [r["state"] for r in rows]
    result["inside"] = [r.get("both_in_final") for r in rows]
    result["elapsed_ns"] = phases[0]["wait"]
    result["exit_minus_return_ns"] = [r.get("exit_minus_signal_ns") for r in rows]
    result["wake_to_delivery_ns"] = [r.get("delivery_minus_awake_ns") for r in rows]
    return result


def report(take):
    checked = summarize(take)
    if not checked["verified"]:
        return dict(verified=False, stage=take["stage"])
    tracks = take["cycles"]
    request = validate(tracks)
    states = Counter()
    rows = []
    windows = take["period_workers"]["gap_windows"]
    for item in take["one_packet"]:
        if not item["matched"]:
            states["unmatched"] += 1
            continue
        indices = item["indices"]
        row = pair(*(tracks[k]["gaps"][indices[k]] for k in TRACKS))
        states[row["state"]] += 1
        waits = [windows[k][indices[k]]["paired"] for k in TRACKS]
        rows.append(dict(start=item["start"], waits=waits, **row))
    return dict(verified=True, request_ms=request, states=dict(states), rows=rows)


if __name__ == "__main__":
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    print(json.dumps(report(json.loads(parser.parse_args().file.read_text(encoding="utf-8")))))
