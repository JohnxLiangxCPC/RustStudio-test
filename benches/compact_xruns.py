"""Join compact recorder gaps to unambiguous follower counters during the worker sample."""
from collections import Counter, defaultdict
import json

from compact_gaps import INPUTS, WAITS, read_track
from lite_steady_edges import adjacent_returns, scope
from pipewire_cycles import ticks
from probe_drivers import verify
from probe_relink import trace_timing
from recording_xruns import mixer_report
from worker_trace_pair import NODES


def wait_classes(text, name, edges, detailed):
    _, timing, _ = trace_timing(text, name, detailed)
    for edge, (prior, _, _) in zip(edges[:detailed], timing, strict=True):
        wait = edge["wait_ns"]
        edge["wait_class"] = "U" if wait is None else "L" if wait*48000 >= prior*10**9 else "S"


def compare(name, node, cycles, edges, packets, ranges):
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
        bucket = windows.setdefault(WAITS[edge["wait_class"]], {})
        item = bucket.setdefault(state, dict(gaps=0, missing=0))
        item["gaps"] += 1
        item["missing"] += owned[i]

    # A following cycle can also be part of another gap. Deduplicate
    # increments separately from the per-gap association counts.
    parts = adjacent_returns(rows, 0, packets, counts)
    changes = {k: parts[k] for k in ("interval_only", "shared", "following_only", "remainder")}
    if sum(changes.values()) != counts[-1]-counts[0]:
        raise ValueError("unaccounted follower xrun delta")
    return dict(scopes=dict(scopes), windows=windows, increments=changes)


def analyze(raw, graph, points, text, sizes, summary):
    first, last = points
    profile = dict(separate="shared")
    clocks = verify(json.load(raw), first[1], last[0], graph, profile, sequence=True, repeated=True)
    if clocks["system"] != clocks["microphone"]:
        raise ValueError("expected a shared driver")
    tracks = {}
    for name in INPUTS:
        edges, stats = read_track(text, name, sizes[name])
        wait_classes(text, name, edges, stats["detailed"])
        tracks[name] = dict(gaps=edges)
    _, mix = mixer_report(text, tracks)
    result = {}
    for name, node in zip(INPUTS, NODES, strict=True):
        info = profile["drivers"][name]
        if info["span_ns"] < 55*10**9:
            raise ValueError("insufficient compact profiler coverage")
        view = compare(name, node, clocks[name], tracks[name]["gaps"], sizes[name]["packets"], mix["ranges"])
        attributed = sum(item["missing"] for bucket in view["windows"].values() for item in bucket.values())
        losses = summary[name]["mix"]
        if attributed != sum(losses[k] for k in ("detailed", *WAITS.values())):
            raise ValueError("inconsistent ownership in compact profiler windows")
        result[name] = dict(view, cycles=info["cycles"], frames=info["step_frames"], xruns=info["xruns"])
    return result
