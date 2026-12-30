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


def recovery(start, stop, windows, edge, events, route):
    """Count the observed loss, without treating the sampling cutoff as a return."""
    limit = windows[-1]["start"] + windows[-1]["frames"]
    end = min(stop, limit)
    result = dict(observed_frames=end-start, recovered_at=None, recovery_window=None,
                  continuation=None)
    if stop < limit:
        result["recovered_at"] = stop
        result["recovery_window"] = next(
            (j for j, w in enumerate(windows) if w["start"] <= stop < w["start"]+w["frames"]), None)
    if edge is None:
        return result

    # A sparse driver trace may miss later cycles. Keep those samples separate
    # from samples on observed edges where the input counter stayed flat.
    after = edge["start"] + edge["frames"]
    frames = dict(rising=0, flat=0, unobserved=max(0, end-after))
    if end > after:
        for event in events:
            if event["start"] >= end:
                break
            if event["start"] >= after:
                overlap = min(end-event["start"], event["frames"])
                frames["rising" if event["xruns"][route] else "flat"] += overlap
                frames["unobserved"] -= overlap
    result["continuation"] = frames
    return result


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
        for start, stop in spans:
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
                       rising=bool(edge["xruns"][i]) if edge else None,
                       **recovery(start, stop, windows, edge, mix["events"], i))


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
                frames = event["observed_frames"]
                counts["observed_frames"] += frames
                if event["recovered_at"] is None:
                    counts["cut_off"] += 1
                else:
                    counts["recovered"] += 1
                    counts["longest_recovered"] = max(counts["longest_recovered"], frames)
                    if event["recovery_window"] is None:
                        counts["recovered_in_read"] += 1
                    elif event["recovery_window"] == event["window"]:
                        counts["recovered_same_window"] += 1
                later = event["continuation"]
                if later is not None and any(later.values()):
                    counts["continued"] += 1
                    for label, count in later.items():
                        counts["continued_"+label+"_frames"] += count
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


def wait_windows(mix):
    """Assign each schedstat delta once per input, even across multiple loss starts."""
    windows = checked_windows(mix)
    tracks = verified_spans(mix)
    low = windows[0]["start"]
    high = windows[-1]["start"] + windows[-1]["frames"]
    for i, spans in enumerate(tracks):
        for j, w in enumerate(windows):
            start = w["start"]
            end = start + w["frames"]
            # An incomplete observation could be longer than any known loss.
            # A run wholly inside a schedstat read owns neither adjacent delta.
            lengths = [b-a if low <= a and b < high else None
                       for a, b in spans if a < end and b > start]
            longest = None if None in lengths else max(lengths, default=0)
            yield dict(source=("system", "microphone")[i], window=j, start=start,
                       frames=w["frames"], longest=longest, missing=w["missing"][i],
                       elapsed_ns=w["elapsed_ns"], wait_ns=w["wait_ns"])


def summarize_waits(rows):
    totals = defaultdict(Counter)
    for row in rows:
        for nice, mode, mix in takes(row):
            for w in wait_windows(mix):
                counts = totals[nice, mode, w["source"], w["longest"]]
                counts["windows"] += 1
                for key in ("missing", "elapsed_ns", "wait_ns"):
                    counts[key] += w[key]
    for (nice, mode, source, longest), counts in totals.items():
        yield dict(nice=nice, mode=mode, source=source, longest=longest,
                   wait_ms_per_s=round(1000*counts["wait_ns"]/counts["elapsed_ns"], 2), **counts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("observations", type=argparse.FileType("r", encoding="utf-8"))
    parser.add_argument("--waits", action="store_true", help="group scheduler windows by longest overlapping loss")
    parser.add_argument("--details", action="store_true", help="list individual starts or scheduler windows")
    args = parser.parse_args()
    data = (json.loads(line.removeprefix("::notice::LITE ")) for line in args.observations if line.strip())
    if args.details:
        inspect = wait_windows if args.waits else locate
        for line, row in enumerate(data, 1):
            for take, (nice, mode, mix) in enumerate(takes(row), 1):
                for event in inspect(mix):
                    print(json.dumps(dict(row=line, take=take, nice=nice, mode=mode, **event)))
    else:
        aggregate = summarize_waits if args.waits else summarize
        for result in aggregate(data):
            print(json.dumps(result, sort_keys=True))
