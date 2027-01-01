"""Observe a silent second playback client joining and leaving a live Full HD recording."""
import json
import subprocess

from probe_drivers import INPUTS, check_packet_order, size_clocks, switch_summary
from recording_content import SHORT, stereo_windows
from recording_xruns import profiles
from worker_trace_pair import NODES, PORTS, stop, wait_for

NAME = "studio-temporary-player"
SCHEDULE = (1, 14, 15, 16, 44, 45, 46, 58)


def join(start, run, nodes, link, client, audio, silence, frames):
    proc = start(["pw-play", "--target", "0", "--latency", str(frames), "-P",
                  "{ node.name=" + NAME + " }", silence], client, stderr=subprocess.DEVNULL)
    node, serial = wait_for(proc, lambda: nodes(audio).get(NAME))
    objects = json.loads(run(audio, "pw-dump"))
    props, = [o["info"]["props"] for o in objects if o["id"] == node]
    if props["object.serial"] != serial or props.get("node.latency") != f"{frames}/48000":
        raise ValueError("temporary playback request changed")
    run(audio, "pw-cli", "set-param", str(node), "PortConfig", PORTS.replace("Input", "Output"))
    link(NAME+":output", "test-output:playback")
    return proc


def leave(player, recorder, nodes, audio):
    if player.poll() is not None:
        raise RuntimeError("temporary player exited before removal")
    stop(player)
    wait_for(recorder, lambda: NAME not in nodes(audio))


def schedule_report(points, *, player_first=False):
    from pipewire_retry_recording import worker_intervals
    if len(points) != 6:
        raise ValueError("expected three steady samples and two transitions")
    rows = worker_intervals(points)
    first, second = ("leave", "join") if player_first else ("join", "leave")
    return [dict(phase=phase, span_ns=span, cpu_ns=cpu, wait_ns=wait, slices=slices)
            for phase, (span, cpu, wait, slices) in zip(
                ("before", first, "during", second, "after"), rows, strict=True)]


def verify_admission(text, name, sizes, boundaries):
    """Match changes to the bounded rejection prefix and the device report."""
    import re
    from clock_rejections import rejected
    from probe_packets import attach_packets

    rows, tail = rejected(text, name, sizes)
    resets, = re.findall(rf"^{name}: .* resyncs (\d+), rejected ", text, re.M)
    track = dict(resyncs=int(resets), coverage=dict(accepted=sizes["raw"]-sizes["rejected_frames"]))
    gaps, = re.findall(rf"^{name} input: \d+ packets, forward gaps (\d+),", text, re.M)
    track["timestamp_gaps"] = int(gaps)
    attach_packets(track, text, name, sizes["packets"], len(rows)+tail["omitted"], False)
    trace = track["packet_transitions"]
    if trace["omitted"]:
        raise ValueError("incomplete transition trace")
    for edge, event in zip(boundaries, trace["events"], strict=True):
        if (edge["size"] != event["after"] or any(edge[k] != event[k] for k in
                ("packet", "offset", "wait_ns", "clock", "marked", "corrected"))):
            raise ValueError("packet transition differs from device report")
        index = event["packet"]
        if index in rows:
            row, _ = rows[index]
            if (event["clock"] != "rejected" or row["frames"] != event["after"]
                    or row["start"] != edge["start"] or row["start_step"] != event["before"]+event["offset"]):
                raise ValueError("inconsistent rejection at packet transition")
            edge["rejection"] = "matched"
        elif tail["omitted"] and index > max(rows):
            edge["rejection"] = "unknown"
        elif event["clock"] == "rejected":
            raise ValueError("missing rejection at packet transition")
        else:
            edge["rejection"] = "absent"


def analyze(records, points, frames, sizes, text, *, baseline=512, player_first=False):
    """Check the counter at both sides of each change and retain relative times only."""
    windows = [(a[1], b[0]) for a, b in zip(points[::2], points[1::2], strict=True)]
    clocks = profiles(records)
    result = dict(switch=[baseline, frames, baseline], worker=schedule_report(points, player_first=player_first))
    observed = {}
    for source, node in zip(INPUTS, NODES, strict=True):
        cycles = [c for c in clocks[node] if windows[0][0] <= c["stamp"] <= windows[-1][1]]
        observed[source] = cycles
        raw = sizes[source]
        result[source] = dict(raw, rejected=raw["rejected_frames"],
                              profile=switch_summary(cycles, node, windows, result["switch"]))
    check_packet_order(text, result, observed)
    size_clocks(text, result)
    for name in INPUTS:
        verify_admission(text, name, sizes[name], result[name]["boundaries"])
    return result


def transition_audio(report, pcm, tracks, frames):
    """Use actual per-input packet positions, not the time a client was launched."""
    for name in INPUTS:
        for change in report[name]["boundaries"]:
            if change.get("startup"):
                continue
            origin = change["start"]
            start, end = origin - 10*SHORT, origin + 10*SHORT
            if not 0 <= start < end <= frames:
                raise ValueError("incomplete packet transition audio")
            change["tones"] = stereo_windows(pcm, range(start, end, SHORT))
            change["missing"] = {}
            for source in INPUTS:
                change["missing"][source] = sum(
                    max(0, min(end, row["start"]+row["frames"])-max(start, row["start"]))
                    for row in tracks[source]["losses"])
