"""Measure two interrupted Lite takes on isolated PipeWire graphs.

Worker and follower counters use the monotonic clock. Decoded tone windows
use mix positions. Never infer a sample position from a command timestamp.
"""
import argparse
import json
from pathlib import Path
import re

from audio_gaps import interrupted_coverage
from probe_drivers import verify
from worker_trace_pair import NODES


def capture_phases(records, graph, points):
    from pipewire_retry_recording import worker_intervals

    if len(points) != 4:
        raise ValueError("expected worker samples around one disconnect")
    phases = worker_intervals(points)
    labels = ("connected", "disconnect", "disconnected")
    bounds = [(a[1], b[0]) for a, b in zip(points, points[1:])]
    options = dict(separate="shared", switch=True)
    cycles = verify(records, bounds[0][0], bounds[-1][1], graph, options, sequence=True)
    result = dict(worker={name: dict(elapsed_ns=wall, cpu_ns=cpu, wait_ns=wait, slices=slices)
                          for name, (wall, cpu, wait, slices) in zip(labels, phases, strict=True)})
    for key, node in zip(("system", "microphone"), NODES, strict=True):
        ticks = cycles[key]
        steps = [b["sequence"]-a["sequence"] for a, b in zip(ticks, ticks[1:])]
        if any(delta <= 0 for delta in steps):
            raise ValueError("driver sequence reset during one attempt")
        seen = [node in t["inputs"] for t in ticks]
        if not all(seen) and key == "system":
            raise ValueError("system follower disappeared")
        stages = {}
        for label, (start, end) in zip(labels, bounds, strict=True):
            inside = [t for t in ticks if start <= t["stamp"] <= end]
            counts = [t["inputs"][node] for t in inside if node in t["inputs"]]
            if label == "connected" and (len(counts) < 2 or len(counts) != len(inside)):
                raise ValueError("incomplete connected baseline")
            if label == "disconnected" and len(inside) < 2:
                raise ValueError("missing post-command driver cycles")
            # Do not bridge absent observations. An increase over such an
            # edge remains unassigned even if both endpoints are in a phase.
            edges = [b["inputs"][node]-a["inputs"][node]
                     for a, b in zip(inside, inside[1:])
                     if b["sequence"] == a["sequence"]+1 and node in a["inputs"] and node in b["inputs"]]
            stages[label] = dict(visible=len(counts), absent=len(inside)-len(counts),
                                 edges=len(edges), xruns=sum(edges) if edges else None)
        driver = options["drivers"][key]
        result[key] = dict(phases=stages, xruns=driver["xruns"], irregular=driver["other_steps"],
                           skipped_cycles=sum(delta-1 for delta in steps),
                           unassigned=driver["xruns"]-sum(p["xruns"] or 0 for p in stages.values()))
    return result


def pair_schedules(records, observations):
    (first, a), (second, b) = observations
    if (a[-1][1] >= b[0][0] or any(first[name][1] == second[name][1] for name in NODES)
            or first["Dummy-Driver"] != second["Dummy-Driver"]):
        raise ValueError("expected disjoint attempts and fresh capture nodes on one driver")
    return [capture_phases(records, graph, points) for graph, points in observations]


def tone_overlap(audio, start, saved):
    """Count only complete 10 ms decoded windows, separating a partial boundary."""
    if not 0 <= start < saved or audio["windows"] != saved // 480:
        raise ValueError("terminal microphone gap must reach the published file")
    out = {}
    preceding = {}
    for key in ("system", "microphone"):
        out[key] = {}
        for channel in ("left", "right"):
            weak = audio["independent"][key][channel]
            if (weak != audio["continuous"][key][channel] or weak != sorted(set(weak))
                    or any(type(i) is not int or not 0 <= i < audio["windows"] for i in weak)):
                raise ValueError("inconsistent single-file weak windows")
            # The end of a complete pre-gap window can coincide with
            # the first missing frame. Zero distance is a valid observation.
            ends = [start-(i+1)*480 for i in weak if (i+1)*480 <= start]
            if ends:
                preceding[key+"_"+channel] = ends
            before = len(ends)
            inside = sum(i*480 >= start for i in weak)
            out[key][channel] = [before, len(weak)-before-inside, inside]
    return dict(weak=out, preceding_frames=preceding, full_gap_windows=max(0, audio["windows"]-(start+479)//480))


def compare_zero_tail(start, zeros, preceding):
    """Compare decoded weak windows with the bounded, pre-gain zero run."""
    out = {}
    for side, frames in zeros.items():
        if not 0 <= frames <= min(2400, start):
            raise ValueError("invalid zero count before microphone gap")
        ends = preceding.get("microphone_"+side, [])
        # A window touching the start without entering the run is outside.
        full = sum(d+480 <= frames for d in ends)
        partial = sum(d < frames < d+480 for d in ends)
        windows = max(0, start//480 - (start-frames+479)//480)
        out[side] = dict(windows=windows, weak_full=full, weak_partial=partial,
                         weak_outside=len(ends)-full-partial)
    return out


def read_attempts(text):
    first, boundary, retry = text.partition("Lite finished first attempt.")
    if (not boundary or boundary in retry or first.count("Lite first failure: ") != 1
            or retry.count("Lite second failure: ") != 1 or "Lite first failure: " in retry
            or "Lite second failure: " in first):
        raise ValueError("expected two distinct Lite failure reports")
    return [read_attempt(part) for part in (first, retry)]


def read_attempt(part):
    rows = [line for line in part.splitlines() if line.startswith("Lite copied Published mix")]
    pattern = (r"Lite copied Published mix \(48000 Hz, end excluded\): 0\.\.(\d+) of (\d+) stereo frames, "
               r"(\d+) after the published range")
    if len(rows) != 1 or not (match := re.fullmatch(pattern, rows[0])):
        raise ValueError("missing or duplicate Lite clipboard range")
    saved, mixed, tail = map(int, match.groups())
    measured = interrupted_coverage(part)
    coverage = measured["coverage"]
    mic = measured["ending_frames"]["microphone"]
    start = mixed-mic
    if (coverage["preroll_frames"] or coverage["mixed_frames"] != mixed or saved != 46400
            or mixed-saved != tail or not 0 < start < saved < mixed):
        raise ValueError("terminal loss disagrees with copied mix")
    prefix = "Lite copied Before final gap  ·  Microphone"
    rows = [line for line in part.splitlines() if line.startswith(prefix)]
    pattern = (prefix + r"  ·  left (\d+), right (\d+) consecutive zero frames "
               r"\(48 kHz, capped at 2400, before volume\)")
    if len(rows) != 1 or not (match := re.fullmatch(pattern, rows[0])):
        raise ValueError("missing or duplicate pre-gap microphone levels")
    left, right = map(int, match.groups())
    return dict(saved=saved, mixed=mixed, tail=tail, gap_start=start, saved_gap=saved-start,
                zero_frames=dict(left=left, right=right),
                other_mic_loss=measured["missing"]["Microphone"]-mic,
                system_loss=measured["missing"].get("System", 0))


def summarize(records, observations, folders, text):
    from pipewire_retry_recording import inspect

    if len(set(folders)) != 2:
        raise ValueError("expected independent recording folders")
    schedules = pair_schedules(records, observations)
    attempts = read_attempts(text)
    for folder, attempt, schedule in zip(folders, attempts, schedules, strict=True):
        decoded = inspect(folder, 30, attempt["mixed"]//1600, interrupted=True,
                          terminal_mic=attempt["gap_start"])
        if decoded["pictures"] != 29 or decoded["segments"] != 1:
            raise ValueError("expected one second of decoded video with one black picture")
        attempt.update(schedule=schedule, **decoded["terminal"])
        attempt["zero_overlap"] = compare_zero_tail(attempt["gap_start"], attempt["zero_frames"],
                                                    attempt["preceding_frames"])
    return attempts


def main():
    from pipewire_retry_recording import trial

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("desktop_test", type=Path)
    parser.add_argument("portal", type=Path)
    parser.add_argument("--reverse", action="store_true", help="exchange the two disconnection delays")
    parser.add_argument("--low-priority", choices=(1, 2), type=int,
                        help="lower only this attempt's private capture thread to nice 19")
    parser.add_argument("--first-channel", choices=("FL", "FR"), default="FL",
                        help="disconnect this microphone channel first on both attempts")
    parser.add_argument("--channel-gap-ms", type=int, choices=(0, 42), default=0,
                        help="pause between channel commands to expose a one-sided interval")
    args = parser.parse_args()
    delays = (680, 550) if args.reverse else (550, 680)
    row = dict(low_priority=args.low_priority, first_channel=args.first_channel,
               channel_gap_ms=args.channel_gap_ms)
    trial(args.desktop_test.resolve(strict=True), args.portal.resolve(strict=True), 30, row,
          profile=True, lite_delays=delays)
    for index, (delay, attempt) in enumerate(zip(delays, row["attempts"], strict=True), 1):
        nice = 19 if args.low_priority == index else 0
        data = dict(attempt=index, delay_ms=delay, nice=nice, first=args.first_channel,
                    channel_gap_ms=args.channel_gap_ms, **attempt)
        print("::notice::LITE " + json.dumps(data, separators=(",", ":")))


if __name__ == "__main__":
    main()
