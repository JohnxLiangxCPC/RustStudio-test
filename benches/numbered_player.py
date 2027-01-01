"""Isolated playback interruption controls for synthetic labelled recordings."""
import argparse
import json
from pathlib import Path

from audio_hold_report import overlap
from capture_slice_xruns import cycle_controls, number
from numbered_return_report import compare
from pipewire_cycles import ticks
from pipewire_retry_recording import zero_packets


def offsets(text, confirmed_start):
    """Keep only the relative clock sampled by the private fixture."""
    return [[packet, row["cycle"]-ticks(confirmed_start)]
            for packet, row in zero_packets(text, "system").items()]


def inspect_hold(take):
    """Locate raw system deliveries, independently of actual mixer playout."""
    pause = take.get("audio_player_pause")
    if not isinstance(pause, dict) or "numbered_returns" not in take:
        raise ValueError("expected a numbered playback interruption")
    start = number(pause["offset_ns"])
    end = start+number(pause["observed_ns"])
    if (start < number(pause["confirmation_ns"])
            or end+number(pause["resume_ns"]) > number(take["capture_schedule"]["inner_ns"])):
        raise ValueError("playback hold outside counter interval")
    tracks = take["cycles" if take["stage"] == "complete" else "packets"]
    gaps = overlap(pause, tracks)
    duration = pause["confirmed_ticks"]
    data = take["numbered_returns"]
    boundaries = dict(zip(data["gap_packets"], pause["packet_offsets"]["system"], strict=True))
    zeros = data["zero_reads"]["packets"]
    result = []
    last = None
    for row, (packet, at) in zip(zeros, pause["zero_ticks"], strict=True):
        if number(packet) != row["packet"] or type(at) is not int:
            raise ValueError("invalid playback hold delivery index")
        step = row["cycle_step"]
        if packet == 0:
            if step is not None:
                raise ValueError("unexpected first packet predecessor")
            last = packet, at
            continue
        if type(step) is not int:
            raise ValueError("invalid playback hold clock step")
        if packet in boundaries and list(boundaries[packet]) != [at-step, at-duration]:
            raise ValueError("playback hold gap boundaries disagree")
        if last is not None and last[0]+1 == packet and last[1]+step != at:
            raise ValueError("consecutive zero clocks disagree")
        last = packet, at
        # Compare scheduled cycle brackets. A callback can run much later.
        inside = max(0, min(at, duration)-max(0, at-step)) if step > 0 else None
        result.append(dict(packet=packet, start=at-step, end=at, overlap=inside))
    return dict(requested_ms=pause["requested_ms"], observed_ns=pause["observed_ns"],
                confirmed_ticks=duration, gaps=gaps, zero_edges=result)


def report(takes):
    from capture_slice_report import recording_conditions

    if not takes:
        raise ValueError("missing private playback trials")
    results = []
    baseline = None
    for i, take in enumerate(takes, 1):
        held = "audio_player_pause" in take
        mode, config, _ = recording_conditions(take, player_trial=held)
        if baseline is None:
            baseline = (mode, config)
        if (mode, config) != baseline:
            raise ValueError("changed playback trial workload")
        row, = cycle_controls([take], player_trial=held)
        summary = compare(take)
        results.append(dict(take=i, mode=mode, continuous_clock=row["continuous_clock"],
                            missing=row["missing"], shared=row["shared"], route=summary["route"],
                            zero_reads=summary["zero_reads"], silence=summary["silence"],
                            gaps=summary["source_edges"]["gaps"],
                            channels=summary["channels"], boundaries=summary["coverage"]["boundaries"],
                            hold=inspect_hold(take) if held else None))
        if "aac_silence" in summary:
            results[-1]["aac_silence"] = summary["aac_silence"]
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(report(json.loads(args.report.read_bytes())["takes"]), indent=2))
    except (KeyError, ValueError, TypeError, IndexError, OSError) as exc:
        parser.error(str(exc))
