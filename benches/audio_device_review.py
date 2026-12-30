"""Summarize saved audio_probe_report JSON for review without opening a device."""
import argparse
import json
import math
from pathlib import Path

from mix_buckets import RATE
from pulse_pairs import MAX_TRACE_SECONDS, checked_pulses, pulse_excursion

INPUTS = ("system", "microphone")
HOUR = 3600 * RATE


def integer(row, key, minimum=0):
    value = row[key]
    if type(value) is not int or value < minimum:
        raise ValueError(f"invalid {key}")
    return value


def bounds(report):
    seconds = integer(report, "requested_seconds", 1)
    frames = integer(report, "mixed_frames", 1)
    # Host callbacks may overlap the end of the wall-clock request.
    if seconds > MAX_TRACE_SECONDS or frames % 480 or frames > (seconds+1)*RATE:
        raise ValueError("invalid mix duration")
    return seconds, frames


def track_summary(track, mixed):
    missing = integer(track, "missing")
    if missing >= mixed or missing != sum(integer(track, k) for k in ("expired", "holes", "underrun")):
        raise ValueError("inconsistent missing frames")
    result = dict(missing=missing, resyncs=integer(track, "resyncs"), clock=None, coverage=None)
    clock = track["clock"]
    measured = 0
    if clock is not None:
        measured = integer(clock, "input_frames", 1)
        ticks = integer(clock, "elapsed_ticks", 1)
        windows = integer(clock, "windows", 1)
        outside = integer(clock, "outside_limit")
        mean = (measured-ticks)*1_000_000/ticks
        ppm = clock["mean_ppm"]
        if (type(ppm) not in (int, float) or not math.isfinite(ppm) or abs(mean-ppm) > .005001
                or not RATE*windows <= measured < (RATE+9600)*windows or outside > windows):
            raise ValueError("inconsistent clock measurement")
        result["clock"] = dict(mean_ppm=ppm, measured=measured, windows=windows, outside_limit=outside)
    if "coverage" in track:
        coverage = track["coverage"]
        accepted = integer(coverage, "accepted", 1)
        pending = integer(coverage, "pending", 1)
        interrupted = integer(coverage, "interrupted")
        if (integer(coverage, "measured") != measured or pending >= RATE+9600
                or measured+pending+interrupted != accepted):
            raise ValueError("inconsistent clock coverage")
        result["coverage"] = dict(accepted=accepted, interrupted=interrupted, pending=pending,
                                  measured_percent=100*measured/accepted)
    return result


def comparison(pulses, seconds, frames):
    """Recheck the signed endpoints and extrema using the same rules as the probe reader."""
    keys = ("pairs", "system_first", "system_last", "first_frames", "last_frames",
            "min_frames", "max_frames", "change_frames")
    values = [integer(pulses, k, -RATE) for k in keys]
    verified = checked_pulses(seconds, frames, *values)
    return dict(verified, peak_change_frames=pulse_excursion(verified)["frames"])


def capture(report, *, baseline):
    if report.get("interrupted", False) is not False:
        raise ValueError("expected a completed probe")
    seconds, frames = bounds(report)
    if report.get("report_type") not in (None, "offline_clock_replay"):
        raise ValueError("unknown probe type")
    needs = []
    if report.get("report_type") == "offline_clock_replay":
        needs.append("offline_replay")
    if baseline and (seconds < 3600 or frames < HOUR):
        needs.append("short_mix")
    tracks = {name: track_summary(report[name], frames) for name in INPUTS}
    system, mic = (tracks[k]["missing"] for k in INPUTS)
    both = integer(report, "both_missing")
    if not max(0, system+mic-frames) <= both <= min(system, mic):
        raise ValueError("impossible simultaneous loss")
    if baseline:
        for name, track in tracks.items():
            if track["clock"] is None:
                needs.append(name+"_clock_unavailable")
            if track["coverage"] is None:
                needs.append(name+"_coverage_unavailable")
    pulses = None
    if "pulses" in report:
        pulses = comparison(report["pulses"], seconds, frames)
    else:
        needs.append("no_pulse_comparison")
    return dict(requested_seconds=seconds, mixed_frames=frames, any_missing=system+mic-both,
                both_missing=both, tracks=tracks, pulses=pulses, limitations=needs)


def review(baseline, origin):
    hour = capture(baseline, baseline=True)
    return dict(declared_origin=origin, baseline=hour,
                physical_hour_for_review=origin == "physical" and not hour["limitations"])


def unique_fields(pairs):
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError("duplicate report field")
    return row


def read(path):
    with path.open(encoding="utf-8-sig") as file:
        return json.load(file, object_pairs_hook=unique_fields)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path, help="one complete audio_probe_report JSON")
    parser.add_argument("--origin", choices=("physical", "synthetic", "unknown"), default="unknown",
                        help="operator declaration for the supplied observations")
    args = parser.parse_args()
    try:
        result = review(read(args.baseline), args.origin)
        print(json.dumps(result, indent=2, allow_nan=False))
    except (OSError, KeyError, ValueError, OverflowError, TypeError, AttributeError, RecursionError):
        parser.error("invalid or unreadable dual-input evidence")
    if not result["physical_hour_for_review"]:
        parser.exit(1, "physical hour evidence incomplete\n")


if __name__ == "__main__":
    main()
