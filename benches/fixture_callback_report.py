"""Pair worker waits and native callbacks with both sides of a shared packet loss."""
from collections import Counter

from fixture_cadence import RATE, TRACKS
from fixture_intact_report import STATES, summarize
from pipewire_cycles import validate_route_callbacks


def band(ns, frames):
    if ns is None:
        return "unknown"
    if type(ns) is not int or ns < 0:
        raise ValueError("invalid poll duration")
    return ("short", "one", "two_or_more")[min(2, ns*RATE//(frames*10**9))]


def intervening(dispatch):
    """Only callbacks between the previous delivery and the final poll."""
    total = dispatch.get("intervening")
    counts = dispatch.get("counts")
    cb = (dispatch.get("earlier") or {}).get("callback")
    if total is not None and (type(total) is not int or total < 0):
        raise ValueError("invalid intervening poll count")
    if counts is None:
        if cb is not None:
            raise ValueError("callback without poll counts")
        return "none" if total == 0 else "unknown"
    n = counts["with_callback"]
    if total is None or type(n) is not int or not 0 <= n <= total:
        raise ValueError("inconsistent callback count")
    if cb is not None and (not n or cb["count"] != n):
        raise ValueError("inconsistent callback details")
    if not n:
        return "no_audio" if total else "none"
    if cb is None or "routes" not in cb:
        return "unattributed"
    validate_route_callbacks(cb["routes"], n)
    return " ".join(cb["routes"])


def route(edge, gap, admission, period):
    data = edge["dequeues"]
    post, step = data["post"], data["successor"]
    if (step is None or step["frames"] != period or step["cycle_step"] != period
            or step["driver_step"] != period or step["timestamp_offset"] != 0
            or step["net_timestamp_offset"] != period or edge["driver"] != 2*period
            or edge["cycle"] != 2*period or edge["offset"] != period):
        raise ValueError("irregular clock in covered comparison")
    if (admission["packet"] != edge["packet"] or any(
            not admission[k]["accepted"] or admission[k]["late_frames"]
            for k in ("prior", "returning", "following"))):
        raise ValueError("unconfirmed packet admission")
    if post is not None and (post["clock"] == "rejected" or post.get("successor_clock") == "rejected"):
        raise ValueError("inconsistent post-gap admission")
    queues = data["queues"]
    ordered = [queues[k] for k in ("prior", "next", "successor")]
    fields = ("available", "queued_buffers", "queued_size", "buffered_frames")
    if (any(not isinstance(q, dict) or set(q) != set(fields) or any(
            type(q[k]) is not int or not 0 <= q[k] < 2**bits for k, bits in zip(fields, (32, 32, 64, 64)))
            for q in ordered) or [q["available"] for q in ordered[:2]] != edge["native"]["available"]):
        raise ValueError("inconsistent native queues")
    before, after, _ = ordered
    if (before["queued_size"]-after["queued_size"] != edge["queue"]
            or before["buffered_frames"]-after["buffered_frames"] != edge["buffer"]):
        raise ValueError("queue disagrees with timing corrections")
    dispatch = gap["dispatch"]
    poll = dispatch.get("poll_ns") or {}
    handoff = dispatch.get("handoff_ns")
    wait = post and post["scheduler"]
    return dict(callbacks=intervening(dispatch), empty=gap["empty"],
                final_wait=band(poll.get("wait"), period),
                handoff=band(handoff["total"] if handoff else None, period),
                next_wait=band(wait["runnable_wait_ns"] if wait else None, period),
                queues=[tuple(q[k] for k in fields) for q in ordered])


def report(take):
    """Keep the denominator, even when the driver cannot uniquely locate an event."""
    controls = summarize(take)
    if not controls["verified"]:
        return dict(verified=False, stage=take["stage"])
    n = take["numbered_period"]
    edges = {name: [e for e in take["fixture_steps"][name]["edges"] if "gap" in e] for name in TRACKS}
    windows = take["period_workers"]["gap_windows"]
    states, groups = Counter(), Counter()
    for item in take["one_packet"]:
        if not item["matched"]:
            states["unmatched"] += 1
            continue
        if item["intact"]["after"]["state"] not in STATES:
            states["unconfirmed_after"] += 1
            continue
        indices = item["indices"]
        if any(windows[k][indices[k]]["paired"] != "short_short" for k in TRACKS):
            states["other_wait"] += 1
            continue
        if any("dequeues" not in edges[k][indices[k]] for k in TRACKS):
            states["missing_trace"] += 1
            continue
        states["compared"] += 1
        rows = []
        for name in TRACKS:
            i = indices[name]
            event = route(edges[name][i], take["cycles"][name]["gaps"][i],
                          take["rejections"][name]["gap_packets"][i], n)
            event["xruns"] = (item["xruns"][name]-item["returning"][name],
                              item["returning"][name], item["intact"]["after"]["first"][name])
            rows.append(event)
        # Count a shared position once. The two routes can observe the same poll.
        for key in rows[0]:
            values = tuple(tuple(row[key]) if key == "queues" else row[key] for row in rows)
            groups[(key, values)] += 1
    if (len(take["one_packet"])-states["unmatched"])*n != controls["matched_frames"]:
        raise ValueError("unaccounted matched losses")
    return dict(verified=True, period=n, states=dict(states),
                groups=[[key, values, count] for (key, values), count in groups.items()])


if __name__ == "__main__":
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    args = parser.parse_args()
    try:
        result = report(json.loads(args.file.read_bytes()))
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
        parser.error("invalid callback or native packet evidence")
    print(json.dumps(result, indent=2))
