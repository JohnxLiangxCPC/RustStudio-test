"""Group exact mixer losses by the worker and counter bounds of their native gap."""
from collections import Counter

from fixture_cadence import TRACKS, PACKET, RATE
from fixture_native import inspect
from fixture_repeat import matches, source_evidence
from numbered_route import ROLES


def wait_band(pair, period=PACKET):
    lo, hi = pair
    if (any(type(n) is not int or n < 0 for n in pair if n is not None)
            or None not in pair and lo > hi):
        raise ValueError("invalid wait bounds")
    if lo is not None and lo*RATE >= period*10**9:
        return "long"
    if hi is not None and hi*RATE < period*10**9:
        return "short"
    return "unknown"


def check_window(row, edge, name, period=PACKET):
    if (type(row["packet"]) is not int or type(row["step"]) is not int
            or (row["packet"], row["step"]) != (edge["packet"], edge["cycle"])):
        raise ValueError("wrong return interval")
    waits = row.get("wait_bounds_ns")
    pair = None if waits is None else "_".join(wait_band(waits[k], period) for k in ("server", "capture"))
    if pair != row["paired"] or row["step"] <= 0 and pair is not None:
        raise ValueError("inconsistent worker interval")
    readings = row["xruns"]
    if set(readings) != set(ROLES):
        raise ValueError("missing graph counter")
    endpoints = set()
    for item in readings.values():
        if item is None:
            endpoints.add(None)
            continue
        lo, hi = item["minimum"], item["maximum"]
        a, b = item["observations"]
        if (any(type(v) is not int for v in (lo, hi, a, b)) or not 0 <= lo <= hi
                or min(a, b) < 1 or a == b == 1 and lo != hi or row["step"] <= 0):
            raise ValueError("invalid xrun bounds")
        endpoints.add((a, b))
    if len(endpoints) != 1:
        raise ValueError("different xrun endpoints")
    item = readings[name]
    if item is None:
        return "unobserved"
    delta = edge["xrun_delta"]
    if delta is not None and not item["minimum"] <= delta <= item["maximum"]:
        raise ValueError("xrun outside counter bounds")
    return "rise" if item["minimum"] else "ambiguous" if item["maximum"] else "flat"


def repeat_timing(steps, pairs, snapshots, spans, name, period):
    """Decompose both timestamp steps, but attribute worker data only to the gap."""
    by_packet = {e["packet"]: e for e in steps}
    if len(by_packet) != len(steps) or snapshots["omitted"]:
        raise ValueError("need complete, unique repeat edges")
    events = []
    previous = -1
    for pair, snapshot in zip(pairs, snapshots["rows"], strict=True):
        p, i = pair["packet"], pair["gap"]
        if (not previous < p or p != snapshot["packet"] or snapshot["frames"] != period
                or not 0 <= i < len(spans) or p-1 not in by_packet or p not in by_packet):
            raise ValueError("unmatched repeat timing")
        previous = p
        left, right = by_packet[p-1], by_packet[p]
        if left.get("gap") != i or "gap" in right:
            raise ValueError("wrong repeated gap")
        terms = {}
        for key in ("cycle_extra", "queue", "buffer", "delay"):
            values = [left[key], right[key]]
            if any(type(v) is not int for v in values):
                raise ValueError("invalid timestamp component")
            if any(values):
                terms[key] = values
        for j, edge in enumerate((left, right)):
            if (edge["prior"] != period or edge["width"] != period
                    or edge["cycle_extra"] != edge["cycle"]-period
                    or edge["offset"] != (period if j == 0 else -period)
                    or sum(v[j] for v in terms.values()) != edge["offset"]):
                raise ValueError("inconsistent repeat steps")
        state = check_window(spans[i], left, name, period)
        events.append(dict(packet=p, driver=[left["driver"], right["driver"]], terms=terms,
                           gap_wait=spans[i]["paired"], gap_xrun=state, intact=snapshot["intact"]))
    return events


def audit(take):
    report = inspect(take)
    period = take.get("numbered_period", PACKET)
    if "numbered_period" in take:
        workers = take["period_workers"]
        if workers.get("period") != period or workers["span_ns"] < 55*10**9:
            raise ValueError("incomplete worker period evidence")
    else:
        workers = take["rejoin"]["workers"]
    if workers["status"] != "observed" or "audio_server_pause" in take or "audio_player_pause" in take:
        raise ValueError("expected an unforced worker observation")
    tracks = take["cycles"] if take["stage"] == "complete" else take["packets"]
    verified = matches(source_evidence(take, tracks["system"]))
    result = dict(stage=take["stage"], mix=report["mix"])
    for name in TRACKS:
        spans = workers["gap_windows"][name]
        edges = [e for e in take["fixture_steps"][name]["edges"] if "gap" in e]
        rows = report["tracks"][name]["rows"]
        losses = tracks[name]["mix_returns"]
        exact = {(m["gap"], m["start"], m["end"]) for m in losses if "gap" in m}
        # Assign a loss only once and only if all boundaries and the gap index agree.
        groups = Counter()
        details = []
        neighbors = {}
        for r in take["rejections"][name]["rows"]:
            for k in r["neighbors"]:
                neighbors.setdefault(k["gap"], []).append([r["packet"], k["role"], r["mix_overlap"]])
        for i, (w, e, raw) in enumerate(zip(spans, edges, rows, strict=True)):
            state = check_window(w, e, name, period)
            end = raw["raw_end"]
            start = end-raw["gap_frames"]
            key = (i, start, end)
            if key in exact:
                groups[w["paired"] or "unobserved", state, name == "system" and start in verified] += end-start
            if i in neighbors:
                details.append(dict(packet=w["packet"], index=i, exact=key in exact, refusals=neighbors[i],
                                    frames=end-start, xruns=w["xruns"], waits_ns=w.get("wait_bounds_ns")))
        result[name] = dict(gaps=len(rows), neighbors=details,
                            unmatched_frames=take["capture"][name]-sum(groups.values()),
                            groups=[[pair, state, labelled, n] for (pair, state, labelled), n in groups.items()])
        snapshots = take["rejections"][name].get("repeated_returns", {}).get("snapshots")
        if snapshots is not None:
            result[name]["repeats"] = repeat_timing(take["fixture_steps"][name]["edges"],
                                                   take["repeat_mix"][name], snapshots, spans, name, period)
    return result


if __name__ == "__main__":
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    args = parser.parse_args()
    try:
        result = audit(json.loads(args.file.read_text()))
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
        parser.error("invalid or incomplete gap and worker report")
    print(json.dumps(result, indent=2))
