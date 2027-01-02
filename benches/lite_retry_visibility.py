"""Withdraw only a Lite retry client's visibility of the synthetic microphone."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import time

from audio_gaps import interrupted_coverage
from lite_aac_tail import copied_tails
from lite_mic_removal import check_graph
from pipewire_access import permissions, readable_graph
from pipewire_audio import verify_private
from pipewire_manual_recovery import active_client
from pipewire_retry_recording import (capture_links, capture_task, inspect, inventory, trial,
                                      verify_recorder, worker_intervals)
from probe_drivers import verify
from worker_trace_pair import NODES

REASON = ("Cannot verify the original PipeWire microphone. "
          "Check the original microphone source, its routing and the app's audio permissions.")


def checked_change(original, current, target):
    if (len(original) != 1 or original[0][0] != "default" or "r" not in original[0][1]
            or current != [*original, (str(target), "-----")]):
        raise ValueError("expected only the original microphone to become hidden")


def published(folder):
    files = inventory(folder, True)
    if len(files) != 2:
        raise ValueError("expected exactly two complete retry segments")
    return [hashlib.sha256(p.read_bytes()).digest() for p in files]


def hide_source(env, root, run, graph, task, session, portal, desktop):
    verify_private(env, root)

    def route():
        objects = json.loads(run(env, "pw-dump"))
        check_graph(objects, graph)
        if capture_task(objects, graph) != task:
            raise ValueError("different private audio worker")
        return str(active_client(objects, graph)), capture_links(objects, graph)

    client, links = route()
    target = graph["tone-mic"][0]
    original = readable_graph(env, client)
    # Keep the client alive until permission readback and route verification.
    # Use a pidfd so cleanup cannot resume a recycled process ID.
    fd = os.pidfd_open(int(task.parents[2].name))
    try:
        verify_recorder(task, session, portal, desktop)
        start = time.monotonic_ns()
        signal.pidfd_send_signal(fd, signal.SIGSTOP)
        try:
            while not re.search(r"^State:\s+T\b", (task.parent / "status").read_text(), re.M):
                if time.monotonic_ns()-start >= 50_000_000:
                    raise RuntimeError("private recorder did not stop")
            run(env, "pw-cli", "--", "permissions", client, str(target), "-----")
            checked_change(original, permissions(env, client), target)
            if route() != (client, links):
                raise ValueError("capture route changed during withdrawal")
        finally:
            signal.pidfd_send_signal(fd, signal.SIGCONT)
        elapsed = time.monotonic_ns()-start
        if elapsed >= 200_000_000:
            raise RuntimeError("private permission check exceeded 200 ms")
        return elapsed
    finally:
        os.close(fd)


def reported_loss(text):
    first, retry = text.split("Lite finished first attempt.")
    if (first.count("Lite first failure: ") != 1 or "Lite second failure:" in first
            or "Lite first failure:" in retry or retry.count("Lite second failure: ") != 1
            or "Lite second failure: "+REASON not in retry.splitlines()
            or "00003.partial.mp4 may be unplayable" not in retry):
        raise ValueError("expected the retry to reject the unverified microphone")
    values, = [line for line in retry.splitlines() if line.startswith("Lite retry missing frames:")]
    match = re.fullmatch(r"Lite retry missing frames: (\d+) (\d+)", values)
    if not match:
        raise ValueError("invalid joined retry counts")
    counts = list(map(int, match.groups()))
    mix = interrupted_coverage(retry)
    observed = [mix["missing"].get(k, 0) for k in ("System", "Microphone")] if mix else [0, 0]
    if observed != counts:
        raise ValueError("retry failure disagrees with the joined mixer")
    original = interrupted_coverage(first)
    if not original or not original["ending_frames"]["microphone"]:
        raise ValueError("missing first microphone timeout")
    return [[original["missing"].get(k, 0) for k in ("System", "Microphone")], counts]


def failed_repeats(text):
    """Each failure has its own joined counters and interrupted audio report."""
    from lite_pause_report import LABELS
    from lite_pause_retry import verify_repeats

    inputs = {}
    prefix = "Lite failed Input timestamp gaps  ·  "
    rows = [s for s in text.splitlines() if s.startswith(prefix)]
    for (name, label), line in zip(LABELS.items(), rows, strict=True):
        match = re.match(prefix+label+r"  ·  (\d+) before mixing,", line)
        if not match:
            raise ValueError("unexpected failed input report")
        inputs[name] = dict(gaps=int(match[1]))
    verify_repeats(text, text, "failed", inputs)
    # Both failed attempts print the same labels. Validate each report
    # before combining it with the other attempt's publication counters.
    from clock_rejections import check_first_timing
    prefix = "Lite failed Return to first rejected repeat"
    intervals = [s for s in text.splitlines() if s.startswith("Lite stopped interval")]
    expected = []
    for name, label in LABELS.items():
        report = inputs[name]["rejected_repeats"]
        if not report or not report["packets"]:
            continue
        match = intervals and re.fullmatch(
            rf"Lite stopped interval {name} (\d{{1,20}}) (\d{{1,20}}) (-?\d{{1,20}}|none) (\d{{1,20}}|none)",
            intervals.pop(0))
        if not match:
            raise ValueError("missing stopped repeat interval")
        values = [None if v == "none" else int(v) for v in match.groups()]
        timing = dict(zip(("dequeue_ns", "delivery_ns", "graph_step", "stream_step"), values, strict=True))
        check_first_timing(timing)
        report["first_timing"] = timing
        graph, stream = ("unavailable" if v is None else f"{v} frames" for v in values[2:])
        expected.append(f"{prefix}  ·  {label}  ·  dequeue {values[0]} ns, mixer delivery {values[1]} ns, "
                        f"graph clock {graph}, stream ticks {stream}")
    if intervals or [s for s in text.splitlines() if s.startswith(prefix)] != expected:
        raise ValueError("wrong interrupted repeat interval")
    return {name: item["rejected_repeats"] for name, item in inputs.items()}


def review_visibility(records, observations, folders, text, hashes):
    if (len(folders) != 2 or set(folders[0].parent.iterdir()) != set(folders)
            or published(folders[1]) != hashes):
        raise ValueError("unexpected folder or changed published retry files")
    (first, a), (second, b) = observations
    if (a[-1][1] >= b[0][0] or any(first[k][1] == second[k][1] for k in NODES)
            or any(first[k] != second[k] for k in ("Dummy-Driver", "test-output", "tone-mic"))):
        raise ValueError("expected a new recording on the same private sources")
    losses = reported_loss(text)
    repeats = [failed_repeats(part) for part in text.split("Lite finished first attempt.")]
    tails = copied_tails(folders, text, long_retry=True)
    result = []
    for count, (folder, (graph, points), missing, tail) in enumerate(
            zip(folders, observations, losses, tails, strict=True), 1):
        check = dict(separate="shared")
        verify(records, points[0][1], points[1][0], graph, check, sequence=True)
        wall, cpu, wait, slices = worker_intervals(points[:2])[0]
        pictures = count*30-1
        video = inspect(folder, 30, pictures, interrupted=True)
        if video["pictures"] != pictures or video["segments"] != count:
            raise ValueError("unexpected published picture count")
        drivers = check["drivers"]
        result.append(dict(saved=pictures*1600, missing=missing, aac_tail=tail, weak=video["weak"],
                           rejected_repeats=repeats[count-1],
                           connected=dict(elapsed_ns=wall, cpu_ns=cpu, wait_ns=wait, slices=slices,
                                          cycles=drivers["system"]["cycles"],
                                          xruns=[drivers[k]["xruns"] for k in ("system", "microphone")])))
    return result


def measure(desktop, portal, pair):
    from lite_retry_schedule import pressure_case, pressure_report

    if pair not in (2, 3, 4, 5):
        raise ValueError("expected shared or separate encoder load")
    row = dict(retry_visibility=True, trace_loss=True, first_channel="FL", channel_gap_ms=0,
               pair=pair, **pressure_case(pair))
    trial(desktop, portal, 30, row, profile=True, lite_delays=(550, 1680))
    for index in (1, 2):
        pressure_report(row, index)
    return row


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("desktop", type=Path)
    parser.add_argument("portal", type=Path)
    parser.add_argument("--pair", type=int, choices=(2, 3, 4, 5), required=True)
    args = parser.parse_args()
    print(json.dumps(measure(args.desktop.resolve(strict=True), args.portal.resolve(strict=True), args.pair)))
