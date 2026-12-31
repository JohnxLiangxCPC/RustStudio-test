"""Verify complete 1080p30 captures with connected or briefly disconnected stereo inputs."""
import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import re

from linux_encoder import verify_nice, verify_worker
from lite_gap_callbacks import gap_callbacks
from lite_mixer_onsets import mix_origin
from native_external_load import Competition
from native_priority import positions
from pipewire_cycles import ticks
from pipewire_retry_recording import inspect, trial, worker_intervals
from probe_drivers import INPUTS, verify
from retry_edits import presentation
from rotation_timing import timeout_tones
from stall_profile import shared_frames
from timeout_cut import CutRoute, native_edges, profile_cut
from timeout_wakes import capture_wakes
from video_modes import MODES


def plans():
    # Alternate the cut order with and without a second software encoder.
    for number, (load, source) in enumerate(((None, None), (None, "microphone"), (None, "system"),
                                             (0, "system"), (0, "microphone"), (0, None)), 1):
        yield dict(number=number, fps=30, draft_height=1080, period=256, worker_nice=0, nice=0,
                   full_hd_audio=True, full_hd_cut=source, external_nice=load)


def intervals(trace, frames):
    """Merge adjacent mixer losses even if their classification changed."""
    result = []
    for span in trace["spans"]:
        left = span["start"]
        right = left + span["frames"]
        if not 0 <= left < right <= frames or (result and left < result[-1][1]):
            raise ValueError("invalid mixer interval")
        if result and left == result[-1][1]:
            result[-1][1] = right
        else:
            result.append([left, right])
    return result


def profile(row, text, records, graph, start, end, points, pairs, spans):
    first, startup = Competition.profile_start(records, graph, start, end)
    options = dict(separate="shared", switch=True)
    cycles = verify(records, first, end, graph, options, sequence=True, driver_counts=True,
                    capture_wakes=True)["system"]
    missed = [b["sequence"]-a["sequence"]-1 for a, b in zip(cycles, cycles[1:])]
    if min(missed) < 0 or not first <= points[0][0] < points[-1][1] <= end:
        raise ValueError("invalid capture profile")
    origin = mix_origin(text, INPUTS, private=False)
    route = CutRoute(cycles, origin) if origin is not None else None
    deliveries = {}
    for name in INPUTS:
        trace = gap_callbacks(text, points, name, spans[name], route=route, interrupted=False)
        native_edges(text, name, trace, cycles, records, origin)
        for gap in trace["gaps"]:
            edge = gap["route"]
            gap["driver_minus_raw_start"] = edge["prior_cycle"] + gap["prior_frames"] - gap["start"]
            gap["driver_minus_raw_end"] = edge["return_cycle"] - gap["start"] - gap["frames"]
        deliveries[name] = trace
    result = dict(startup=startup, cycles=len(cycles), skipped=sum(missed),
                  first_cycle_from_mix=ticks(first)-origin if origin is not None else None,
                  xruns={k: options["drivers"][k]["xruns"] for k in INPUTS},
                  worker=worker_intervals(points), wakes=capture_wakes(cycles), deliveries=deliveries)
    if pairs is not None:
        capture, service = zip(*pairs, strict=True)
        if (len(pairs) != 4 or not points[1][1] <= capture[0][0] < service[-1][1] <= points[2][0]
                or any(a[1] > b[0] for a, b in pairs)):
            raise ValueError("unbracketed route change")
        result["link"] = dict(capture=worker_intervals(capture), service=worker_intervals(service))
        losses = spans[row["full_hd_cut"]]
        if origin is not None and len(losses) == 1:
            left, right = losses[0]
            overlap = profile_cut(pairs, cycles, origin, dict(start=left, frames=right-left), points[2][0])
            overlap["before_next_sample_ns"] = overlap.pop("before_retry_ns")
            result["link"]["timing"] = overlap
    if bool(pairs) != bool(row["full_hd_cut"]):
        raise ValueError("unexpected link intervention")
    return result


def review(row, text, folder, records, graph, start, end, points, pairs):
    row["stage"] = "packets"
    source, = re.findall(r"^PipeWire source: (\d+x\d+) VideoFormat::\w+, \d+ conversions", text, re.M)
    frames = row["mix_frames"]
    if frames != 96000 or row["retry_frames"] != 60:
        raise ValueError("unexpected Full HD capture duration")
    worker = verify_worker(text, 2, fps=30)
    verify_nice(text, 0, MODES["1080p30"], worker["frames"])
    row["capture_size"] = source
    row["encoder"] = {k: worker[k] for k in ("mean_ms", "slowest_ms", "over_budget")}
    traces = positions(text, row, shared_frames(text, frames))
    spans = row["spans"] = {k: intervals(traces[k], frames) for k in INPUTS}
    row["profile"] = profile(row, text, records, graph, start, end, points, pairs, spans)
    row["stage"] = "decode"
    cut = row["full_hd_cut"]
    selected = [k for k in INPUTS if spans[k]]
    isolated = cut and selected == [cut] and len(spans[cut]) == 1

    def check(segments, lengths, independent, continuous):
        if not isolated:
            return
        left, right = spans[cut][0]
        gap = dict(start=left, frames=right-left, saved=right-left)
        loss = dict(inputs={cut: {}}, longest=gap)
        packets = [s["audio_packets"] for s in segments]
        leading = [s["leading"] for s in segments]
        row["recovery"] = {}
        for name, pcm in (("independent", independent), ("continuous", continuous)):
            evidence = timeout_tones(pcm, frames, packets, loss, cut, presentation=lengths, leading=leading)
            row["recovery"][name] = evidence["recovered"]

    files = inspect(folder, 30, 60, edited=True, expected_size=(1920, 1080), on_decode=check)
    row["presented"] = presentation(text, files["edits"])
    row["weak"] = files["weak"]
    if (files["segments"] != 3 or files["pictures"] != 60 or row["presented"]["frames"] != 97600
            or not row["presented"]["seeks"]):
        raise ValueError("invalid Full HD edit timeline")
    if cut and not isolated:
        raise ValueError("missing or nonisolated capture loss")
    row["clean_control"] = None if cut else not selected


def run(cli, portal, row):
    with ExitStack() as stack:
        trial(cli, portal, 30, row, profile=True, standalone=True, native_priority=(0, 256),
              external=Competition(stack, row["external_nice"]))
    return row


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cli", type=Path)
    parser.add_argument("portal", type=Path)
    args = parser.parse_args()
    for plan in plans():
        print(json.dumps(run(args.cli.resolve(), args.portal.resolve(), plan), allow_nan=False), flush=True)
