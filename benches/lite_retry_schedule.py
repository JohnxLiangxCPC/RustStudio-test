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


def check_relink(side, before, during, after, *, sustained=False):
    """Only the selected link may change. Never accept a surprise reconnect."""
    other = {"FL": "FR", "FR": "FL"}[side]
    original = before["microphone"]
    if (before["system"] != during["system"] or before["system"] != after["system"]
            or during["microphone"] != {other: original[other]}):
        raise ValueError("unexpected capture link replacement")
    if sustained:
        if after != during:
            raise ValueError("unexpected change while microphone channel was disconnected")
    elif (after["microphone"][other] != original[other]
          or after["microphone"][side] == original[side]):
        raise ValueError("unexpected microphone link replacement")


def capture_phases(records, graph, points):
    from pipewire_retry_recording import worker_intervals

    labels = ("connected", "disconnect", "disconnected")
    if len(points) == 8:
        labels = ("connected", "unlink", "single", "relink", "restored", "disconnect", "disconnected")
    elif len(points) == 6:
        labels = ("connected", "unlink", "single", "disconnect", "disconnected")
    elif len(points) != 4:
        raise ValueError("expected worker samples bracketing each link change")
    phases = worker_intervals(points)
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
            if label in ("connected", "single", "restored") and (len(counts) < 2 or len(counts) != len(inside)):
                raise ValueError(f"incomplete {label} phase")
            if label in ("unlink", "relink") and len(counts) != len(inside):
                raise ValueError("capture follower disappeared during link change")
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


def channel_recovery(attempt, port, *, sustained=False):
    """Find one isolated weak run with at least 50 ms of tone on each side in time."""
    side = {"FL": "left", "FR": "right"}[port]
    if attempt["other_mic_loss"] or attempt["system_loss"]:
        raise ValueError("additional missing input during the single-channel trial")
    # Reserve the final 50 ms for the two terminal unlink commands. Do
    # not guess where a PipeWire command falls on the AAC timeline.
    zeros = attempt["zero_frames"]
    if sustained:
        other = "right" if side == "left" else "left"
        if (attempt["return_status"] != "unconfirmed" or attempt["stereo_return"] is not None
                or zeros[side] != 2400 or zeros[other] >= 480):
            raise ValueError("expected explicit unconfirmed stereo and a single silent tail")
    elif max(zeros.values()) >= 2400:
        raise ValueError("terminal zero run may extend into the recovery window")
    start = attempt["gap_start"]
    # With one link left, only one terminal command is needed. Check
    # the disconnected side all the way to the last complete window.
    limit = (start - (0 if sustained else 2400))//480
    indices = []
    for key, distances in attempt["preceding_frames"].items():
        for distance in distances:
            end = start-distance
            if end % 480 or not 480 <= end <= start:
                raise ValueError("invalid decoded window position")
            if end//480 > limit:
                continue
            if key != "microphone_"+side:
                raise ValueError("unexpected weak tone on an unaffected channel")
            indices.append(end//480-1)
    if len(indices) < 5 or indices != list(range(indices[0], indices[-1]+1)):
        raise ValueError("expected one sustained single-channel interruption")
    begin, end = indices[0], indices[-1]+1
    if sustained:
        if begin < 5 or end != limit:
            raise ValueError("expected initial stereo followed by an uninterrupted weak tail")
        return dict(side=side, weak_start=begin*480, recovered_at=None,
                    weak_windows=end-begin, restored_windows=0)
    if begin < 5 or limit-end < 5:
        raise ValueError("missing sustained baseline or recovery")
    return dict(side=side, weak_start=begin*480, recovered_at=end*480,
                weak_windows=end-begin, restored_windows=limit-end)


def copied_return(part, start):
    """Read the first sustained stereo interval for this attempt only."""
    prefix = "Lite copied Both channels after longest one-sided input  ·  Microphone  ·  "
    rows = [line for line in part.splitlines() if line.startswith(prefix)]
    if not rows:
        return "absent", None
    if rows == [prefix+"50 ms not confirmed"]:
        return "unconfirmed", None
    pattern = prefix + r"50 ms from 00:00:00\.(\d{3}) \(mix frame range (\d+)\.\.(\d+)\)"
    if len(rows) != 1 or not (match := re.fullmatch(pattern, rows[0])):
        raise ValueError("expected one microphone recovery range")
    millis, first, end = map(int, match.groups())
    # The published single-file prefix is shorter than one second.
    if first % 480 or first != millis*48 or end-first != 2400 or end > start:
        raise ValueError("invalid stereo recovery range before terminal loss")
    return "confirmed", first


def match_return(attempt, recovery):
    """A partial boundary block can carry nonzero PCM but a weak decoded tone."""
    first = attempt["stereo_return"]
    if first is None:
        raise ValueError("unconfirmed microphone recovery after temporary unlink")
    delta = recovery["recovered_at"]-first
    if abs(delta) > 480:
        raise ValueError("mixer and decoded stereo recovery differ by more than one window")
    return dict(recovery, mix_return=first, decoded_minus_mix=delta)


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
    status, first = copied_return(part, start)
    return dict(saved=saved, mixed=mixed, tail=tail, gap_start=start, saved_gap=saved-start,
                return_status=status, stereo_return=first,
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


def pressure_case(pair):
    """Mirror the three placements on the second CPU. Vary nice within each pair."""
    from pipewire_retry_recording import recording_pressure
    if not 1 <= pair <= 6:
        raise ValueError("expected one of six Lite pressure pairs")
    # The CLI benchmark also has two shared/nice-19 rows. Lite already
    # compares worker priorities in successive takes using --low-priority.
    case = recording_pressure(pair if pair <= 3 else pair+2)
    return dict(mode=case["mode"], attempt=case["attempt"])


def pressure_report(row, index):
    mode = row["mode"]
    capture, external = row["capture_cpu"], row["encoder_cpu"]
    progress = row["connected_frames"]
    if (len(progress) != 2 or type(capture) is not int or capture < 0
            or mode not in ("idle", "shared", "separate")):
        raise ValueError("invalid Lite pressure pair")
    if mode == "idle":
        if external is not None or progress != [None, None]:
            raise ValueError("unexpected encoder on idle control")
    elif (type(external) is not int or external < 0 or (capture == external) != (mode == "shared")
          or any(type(n) is not int or n <= 0 for n in progress)):
        raise ValueError("encoder placement or progress mismatch")
    return dict(mode=mode, capture_cpu=capture, encoder_cpu=external, frames=progress[index-1])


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
    parser.add_argument("--temporary-cut", choices=("FL", "FR"),
                        help="unlink this microphone side for 120 ms and restore it before terminal loss")
    parser.add_argument("--sustain-on", choices=(1, 2), type=int,
                        help="keep the selected side unlinked on this attempt only")
    parser.add_argument("--pressure-pair", type=int, choices=range(1, 7),
                        help="pin capture and compare idle, separate and shared encoder CPUs in both orders")
    args = parser.parse_args()
    if args.pressure_pair and (args.temporary_cut or args.channel_gap_ms):
        parser.error("pressure pairs require both sides connected until the terminal cut")
    if args.sustain_on and not args.temporary_cut:
        parser.error("--sustain-on needs a side selected by --temporary-cut")
    if args.temporary_cut and args.channel_gap_ms:
        parser.error("the temporary cut requires adjacent terminal disconnect commands")
    delays = (680, 550) if args.reverse else (550, 680)
    row = dict(low_priority=args.low_priority, first_channel=args.first_channel, sustain_on=args.sustain_on,
               channel_gap_ms=args.channel_gap_ms, temporary_cut=args.temporary_cut)
    if args.pressure_pair:
        row.update(pressure_case(args.pressure_pair))
    trial(args.desktop_test.resolve(strict=True), args.portal.resolve(strict=True), 30, row,
          profile=True, lite_delays=delays)
    for index, (delay, attempt) in enumerate(zip(delays, row["attempts"], strict=True), 1):
        if args.temporary_cut:
            sustained = args.sustain_on == index
            phases = attempt["schedule"]["worker"]
            if "single" not in phases or ("restored" in phases) == sustained:
                raise ValueError("unexpected single-channel scheduling phases")
            recovery = channel_recovery(attempt, args.temporary_cut, sustained=sustained)
            attempt["recovery"] = recovery if sustained else match_return(attempt, recovery)
        nice = 19 if args.low_priority == index else 0
        first = args.temporary_cut if args.sustain_on == index else args.first_channel
        data = dict(attempt=index, delay_ms=delay, nice=nice, first=first,
                    channel_gap_ms=args.channel_gap_ms, **attempt)
        if args.pressure_pair:
            data["pressure"] = dict(pair=args.pressure_pair, **pressure_report(row, index))
        print("::notice::LITE " + json.dumps(data, separators=(",", ":")))


if __name__ == "__main__":
    main()
