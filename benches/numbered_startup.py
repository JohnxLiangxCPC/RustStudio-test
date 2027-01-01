"""Compare inherited and recorder-selected worker slices from recording start."""
import argparse
import json
from pathlib import Path

from capture_slice_report import recording_conditions
from capture_slice_xruns import TRACKS, cycle_controls, missing_intervals, number, repeat_samples
from numbered_paths import gap_paths
from numbered_return_report import compare
from numbered_returns import PACKET, RATE
from worker_clock import checked

END = 60 * RATE


def counters(take):
    """Separate lifetime from the interval inside the two scheduler checkpoints."""
    life = checked(take["capture_lifetime"])
    sample = take["capture_schedule"]
    if (life["elapsed_ns"] < sample["outer_ns"] or life["runtime_ns"] < sample["cpu_ns"]
            or life["runnable_wait_ns"] < sample["wait_ns"] or life["timeslices"] < sample["slices"]):
        raise ValueError("scheduler interval exceeds lifetime")

    def wait(ns, lower, upper):
        # A zero schedstat reading may indicate disabled kernel accounting.
        if not ns:
            return None
        scaled = ns * 1_000_000
        return [scaled//upper/1000, -(-scaled//lower)/1000]

    return dict(lifetime_wait_ms_s=wait(life["runnable_wait_ns"], life["elapsed_ns"], life["elapsed_ns"]),
                interval_wait_ms_s=wait(sample["wait_ns"], sample["inner_ns"], sample["outer_ns"]))


def mix_ranges(tracks, capture, silence):
    """Split at one second of media, independently of wall-clock sampling."""
    lost = {}
    for name in TRACKS:
        intervals = missing_intervals(tracks[name]["losses"], 0, END)
        if (sum(b-a for a, b in intervals) != number(capture[name])
                or any(row["start"]+row["frames"] > END for row in tracks[name]["losses"])):
            raise ValueError("inconsistent mix loss positions")
        lost[name] = intervals

    # A timestamp reset can cause two raw runs to describe the same mix positions.
    # Count each position at most once. Partial observations cannot locate zeros.
    verified = []
    for run in silence:
        size = run["packets"]*PACKET
        if run["read"]["both"] == size:
            start = run["position"]
            if start < 0 or start+size > END:
                raise ValueError("received silence outside recording")
            verified.append((start, start+size))
    merged = []
    for a, b in sorted(verified):
        if merged and a <= merged[-1][1]:
            merged[-1] = merged[-1][0], max(b, merged[-1][1])
        else:
            merged.append((a, b))

    def part(left, right):
        def size(a, b):
            return max(0, min(right, b)-max(left, a))

        def shared(first, second):
            return sum(size(max(a, c), min(b, d)) for a, b in first for c, d in second)

        if shared(lost["system"], merged):
            raise ValueError("system silence overlaps missing frames")
        both = shared(lost["system"], lost["microphone"])
        return dict(system_only=sum(size(*s) for s in lost["system"])-both,
                    microphone_only=sum(size(*s) for s in lost["microphone"])-both,
                    shared=both, received_system_silence=sum(size(*s) for s in merged))

    first, rest = part(0, RATE), part(RATE, END)
    if first["shared"]+rest["shared"] != number(capture["both"]):
        raise ValueError("shared loss positions disagree")
    return dict(first_second=first, remaining=rest)


def startup_controls(takes):
    if len(takes) != 4:
        raise ValueError("expected four startup recordings")
    rows = cycle_controls(takes)
    modes = [row["mode"] for row in rows]
    if set(modes) != {"inherited", "native"} or modes != modes[::-1]:
        raise ValueError("expected balanced startup controls")
    if len({recording_conditions(t)[1] for t in takes}) != 1:
        raise ValueError("changed startup workload")
    return rows


def report(takes):
    results = []
    for take, row in zip(takes, startup_controls(takes), strict=True):
        info = compare(take)
        tracks = take["cycles" if row["continuous_clock"] else "packets"]
        if "rejection_error" in take or "silence" not in info or "aac_silence" not in info:
            raise ValueError("incomplete numbered startup trial")
        eligible = [v for v in info["silence"] if v["read"]["both"] == v["packets"]*PACKET]
        best = max(eligible, key=lambda v: v["packets"], default=None)
        longest = info["zero_reads"].get("longest_received")
        if (best is None) != (longest is None):
            raise ValueError("missing stereo silence summary")
        mix = mix_ranges(tracks, take["capture"], info["silence"])
        raw = {}
        for name in TRACKS:
            repeat = repeat_samples(take, name)
            raw[name] = dict(gap_frames=sum(number(g["frames"]) for g in tracks[name]["gaps"]),
                             rejected=take["input_sizes"][name]["rejected_frames"], **repeat)
        counts = (dict(zip(TRACKS, take["worker"]["xruns"], strict=True))
                  if row["continuous_clock"] else row.get("interval_xruns"))
        route = info["route"]
        results.append(dict(take=row["take"], mode=row["mode"], stage=take["stage"],
                            continuous_clock=row["continuous_clock"], interval_xruns=counts,
                            worker=counters(take), mix=mix, raw=raw,
                            longest_received=longest, route_xruns=route.get("totals"),
                            gap_paths=gap_paths(tracks, info),
                            silence=info["silence"], aac_silence=info["aac_silence"],
                            source_edges=info["source_edges"], rejected_labels=info["events"]))
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(report(json.loads(args.report.read_bytes())["takes"]), indent=2))
    except (KeyError, TypeError, ValueError, IndexError, OSError) as exc:
        parser.error(str(exc))
