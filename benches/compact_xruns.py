"""Join compact recorder gaps to unambiguous follower counters during the worker sample."""
from collections import Counter, defaultdict
import json

from compact_gaps import INPUTS, WAITS
from lite_steady_edges import adjacent_returns, scope
from pipewire_cycles import ticks
from probe_drivers import verify
from probe_relink import trace_timing
from worker_trace_pair import NODES


def wait_classes(text, name, edges, detailed):
    _, timing, _ = trace_timing(text, name, detailed)
    for edge, (prior, _, _) in zip(edges[:detailed], timing, strict=True):
        wait = edge["wait_ns"]
        edge["wait_class"] = "U" if wait is None else "L" if wait*48000 >= prior*10**9 else "S"


def rejection_tick(match, observed):
    """The next delivery need not occur on the next scheduled driver tick."""
    if isinstance(match, str) or not observed:
        return "unknown"
    if len(observed) != 1:
        return "ambiguous"
    index, = observed
    _, right = match
    if index == right:
        return "same"
    if index == right+1:
        return "next"
    return "earlier" if index < right else "later"


def compare(name, node, cycles, edges, packets, ranges, events=None):
    by_frame = defaultdict(list)
    for i, cycle in enumerate(cycles):
        by_frame[ticks(cycle["stamp"])].append(i)
        if i and cycle["sequence"] <= cycles[i-1]["sequence"]:
            raise ValueError("unordered profiler sequence")
    counts = [c["inputs"][node] for c in cycles]
    owned = Counter()
    for part in ranges:
        if name in part and len(part[name]["gaps"]) == 1:
            owned[part[name]["gaps"][0]] += part["frames"]
    scopes = Counter()
    windows = {}
    pairs = [] if events is not None else None
    rows = []
    for i, edge in enumerate(edges):
        match = scope(cycles, by_frame, edge["before"], edge["after"])
        row = dict(packet_index=edge["packet_index"])
        rows.append(row)
        if isinstance(match, str):
            row["scope"] = match
            state = "unknown"
        else:
            left, right = match
            during = counts[right]-counts[left]
            after = counts[right+1]-counts[right]
            row.update(scope="matched", ticks=match, xruns=during, next_xruns=after)
            state = ("both" if after else "during") if during else ("after" if after else "neither")
        scopes[row["scope"]] += 1
        wait = WAITS[edge["wait_class"]]
        if events and (event := events.get(edge["packet_index"]+1)) is not None:
            if event["gap"] != i:
                raise ValueError("repeat follows a different delivery")
            pairs.append(dict(gap=i, wait=wait, scope=row["scope"], during=row.get("xruns"),
                              following=row.get("next_xruns"), intact=event["intact"],
                              rejection_tick=rejection_tick(match, by_frame.get(event["cycle"])),
                              dispatch=event["dispatch"], channels=event["channels"],
                              alignment=event["alignment"], prior_missing=event["prior"], repeated_missing=event["repeated"]))
            if "source" in event:
                pairs[-1]["source"] = event["source"]
        bucket = windows.setdefault(wait, {})
        item = bucket.setdefault(state, dict(gaps=0, missing=0))
        item["gaps"] += 1
        item["missing"] += owned[i]

    # A following cycle can also be part of another gap. Deduplicate
    # increments separately from the per-gap association counts.
    parts = adjacent_returns(rows, 0, packets, counts)
    changes = {k: parts[k] for k in ("interval_only", "shared", "following_only", "remainder")}
    if sum(changes.values()) != counts[-1]-counts[0]:
        raise ValueError("unaccounted follower xrun delta")
    if events is not None and len(pairs) != len(events):
        raise ValueError("unmatched repeat deliveries")
    return dict(scopes=dict(scopes), windows=windows, increments=changes, repeat_windows=pairs)


def analyze(raw, graph, points, text, sizes, summary, tracks, ranges):
    first, last = points
    profile = dict(separate="shared")
    clocks = verify(json.load(raw), first[1], last[0], graph, profile, sequence=True, repeated=True)
    if clocks["system"] != clocks["microphone"]:
        raise ValueError("expected a shared driver")
    result = {}
    for name, node in zip(INPUTS, NODES, strict=True):
        info = profile["drivers"][name]
        if info["span_ns"] < 55*10**9:
            raise ValueError("insufficient compact profiler coverage")
        edges = tracks[name]["gaps"]
        wait_classes(text, name, edges, summary[name]["detailed"])
        view = compare(name, node, clocks[name], edges, sizes[name]["packets"], ranges, tracks[name]["events"])
        pairs, counts = view["repeat_windows"], summary[name]["repeats"]
        if (pairs is None) != (counts is None) or pairs is not None and (
                len(pairs) != counts["pairs"]
                or sum(r["gap"] >= summary[name]["detailed"] for r in pairs) != counts["compact"]
                or any(sum(r[k] for r in pairs) != counts[k] for k in ("prior_missing", "repeated_missing"))):
            raise ValueError("inconsistent repeat profiler inventory")
        attributed = sum(item["missing"] for bucket in view["windows"].values() for item in bucket.values())
        losses = summary[name]["mix"]
        if attributed != sum(losses[k] for k in ("detailed", *WAITS.values())):
            raise ValueError("inconsistent ownership in compact profiler windows")
        result[name] = dict(view, cycles=info["cycles"], frames=info["step_frames"], xruns=info["xruns"])
    return result
