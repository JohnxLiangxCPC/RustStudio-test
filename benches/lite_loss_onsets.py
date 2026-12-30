"""Locate exact input loss starts on the connected mix and driver clocks."""
import argparse
from collections import Counter, defaultdict
import json

from lite_loss_lead import checked_windows
from lite_xrun_context import classify, takes


def verified_spans(mix):
    """Reconcile both sources and their actual intersection with every observation."""
    if "loss_spans" not in mix:
        raise ValueError("exact mixer loss spans unavailable")
    tracks = [mix["loss_spans"][name] for name in ("system", "microphone")]
    for spans in tracks:
        previous = -1
        for start, stop in spans:
            if not previous < start < stop:
                raise ValueError("expected disjoint, merged mix loss spans")
            previous = stop
    joint = [(max(a, c), min(b, d)) for a, b in tracks[0] for c, d in tracks[1] if a < d and c < b]
    for row in mix["windows"] + mix["events"]:
        low = row["start"]
        high = low + row["frames"]
        counts = [sum(max(0, min(high, end)-max(low, start)) for start, end in spans)
                  for spans in (*tracks, joint)]
        if counts != row["missing"]:
            raise ValueError("loss spans disagree with window or driver edge")
    return tracks


def locate(mix):
    windows = checked_windows(mix)
    classify(mix)  # Check sparse event order, bounds and per-route group totals.
    tracks = verified_spans(mix)
    low = windows[0]["start"]
    high = windows[-1]["start"] + windows[-1]["frames"]
    for i, spans in enumerate(tracks):
        # A clean-to-missing transition can start in the schedstat read itself.
        # Only the first span reaching the affected window explains that transition.
        transitions = {}
        for j, window in enumerate(windows[1:], 1):
            if windows[j-1]["missing"][i] or not window["missing"][i]:
                continue
            first = next(start for start, end in spans if end > window["start"])
            transitions[first] = j
        for start, _ in spans:
            if not low <= start < high:
                continue
            edge = next((e for e in mix["events"] if e["start"] <= start < e["start"]+e["frames"]), None)
            window = next((j for j, w in enumerate(windows) if w["start"] <= start < w["start"]+w["frames"]), None)
            # A peer can lose samples elsewhere on this same edge. Use the actual
            # first missing sample here, independent of the profiler counters.
            peer = next((a for a, b in tracks[1-i] if a <= start < b), None)
            state = "solo" if peer is None else "simultaneous" if peer == start else "joined"
            yield dict(peer_state=state, peer_rising=bool(edge["xruns"][1-i]) if edge else None,
                       source=("system", "microphone")[i], start=start, window=window,
                       transition=transitions.get(start), edge=edge["edge"] if edge else None,
                       kind=edge["kind"] if edge else "unobserved",
                       rising=bool(edge["xruns"][i]) if edge else None)


def summarize(rows):
    totals = defaultdict(Counter)
    for row in rows:
        for nice, mode, mix in takes(row):
            for name in ("system", "microphone"):
                totals[nice, mode, name]["takes"] += 1
            for event in locate(mix):
                counts = totals[nice, mode, event["source"]]
                kind = event["kind"]
                counts["starts"] += 1
                counts[event["peer_state"]] += 1
                if event["peer_state"] == "solo" and event["rising"] and not event["peer_rising"]:
                    counts["solo_own_rise_only"] += 1
                counts[kind] += 1
                if event["window"] is None:
                    counts["in_read"] += 1
                if event["rising"]:
                    counts[kind+"_rising"] += 1
                if event["transition"] is not None:
                    counts["transitions"] += 1
                    counts["first_"+kind] += 1
                    if event["window"] is None:
                        counts["first_in_read"] += 1
    return [dict(nice=nice, mode=mode, source=source, **counts)
            for (nice, mode, source), counts in sorted(totals.items())]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("observations", type=argparse.FileType("r", encoding="utf-8"))
    parser.add_argument("--details", action="store_true", help="show one row per actual loss start")
    args = parser.parse_args()
    data = (json.loads(line.removeprefix("::notice::LITE ")) for line in args.observations if line.strip())
    if args.details:
        for line, row in enumerate(data, 1):
            for take, (nice, mode, mix) in enumerate(takes(row), 1):
                for event in locate(mix):
                    print(json.dumps(dict(row=line, take=take, nice=nice, mode=mode, **event)))
    else:
        for result in summarize(data):
            print(json.dumps(result, sort_keys=True))
