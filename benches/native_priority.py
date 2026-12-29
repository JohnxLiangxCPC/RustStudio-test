"""Compare OpenH264 scheduling and dual-input audio on the same presentation clock."""
import argparse
import json
from pathlib import Path
import subprocess

from audio_gaps import mix_losses
from native_capture import period_for


TRACKS = ("system", "microphone")


def recorder_error(status, text):
    """Keep the exit status and allowlisted categories without copying stderr."""
    markers = (("queue", "encoder queue full at playout deadline"),
               ("playout", "Linux playout crossed the deadline"),
               ("submission", "Linux playout fell behind the audio clock"),
               ("delivery", "stopped delivering"),
               ("publication", "failed while publishing"),
               ("priority", "OpenH264 nice trial could not verify"),
               ("preflight", "preflight failed"))
    labels = [key for key, marker in markers if marker in text]
    return f"recorder exit {status}, diagnostics {','.join(labels) or 'unknown'}"


def cases(fps):
    if fps not in (30, 60):
        raise ValueError("unsupported frame rate")
    block = [(q, n) for q in (512, 256, 128) for n in (0, 5)]
    return [dict(number=i, fps=fps, period=q, nice=n)
            for i, (q, n) in enumerate(block + block[::-1], 1)]


def references(fps):
    if fps not in (30, 60):
        raise ValueError("unsupported frame rate")
    # Reverse each pair at the second frame rate. No nice adjustment.
    order = [(512, 0), (512, 55), (128, 55), (128, 0)]
    if fps == 60:
        order = [order[i] for i in (1, 0, 3, 2)]
    return [dict(number=i, fps=fps, period=q, nice=0, reference_ms=ms)
            for i, (q, ms) in enumerate(order, 1)]


def driver_cases(fps, *, periods=False):
    if fps not in (30, 60):
        raise ValueError("unsupported frame rate")
    # Repeat each role in both orders, reversing the role order at 60 fps.
    roles = ("microphone", "system") if fps == 30 else ("system", "microphone")
    if periods:
        order = [(role, q) for role in roles for q in (128, 512, 512, 128)]
        return [dict(number=i, fps=fps, period=128, nice=0, driver_mode=role, secondary_period=q)
                for i, (role, q) in enumerate(order, 1)]
    order = [mode for role in roles for mode in ("shared", role, role, "shared")]
    return [dict(number=i, fps=fps, period=128, nice=0, driver_mode=mode)
            for i, mode in enumerate(order, 1)]


def set_periods(template, row):
    """Use identical per-node controls on the equal and mixed pairs."""
    for name, node in zip(TRACKS, ("test-output", "tone-mic"), strict=True):
        marker = f"node.name = {node} "
        if template.count(marker) != 1:
            raise ValueError("ambiguous audio fixture")
        template = template.replace(marker, marker + f"node.force-quantum = {period_for(row, name)} ")
    return template


def overlap(traces, shared, timing, fps):
    """Encoder indices exclude the black lead. Count half-open mix positions once."""
    step = 48000 // fps
    window = timing["windows"]
    first, last = window["first"], window["last"]
    if last != first + 11 or first < 0 or last >= timing["frames"]:
        raise ValueError("invalid peak work window")
    start, stop = first * step, (last + 1) * step
    if not all(traces[name]["complete"] for name in TRACKS):
        raise ValueError("incomplete mixer history")

    def region(left, right):
        system, mic = ({i for span in traces[name]["spans"]
                        for i in range(max(left, span["start"]), min(right, span["start"] + span["frames"]))}
                       for name in TRACKS)
        both = system & mic
        if both != {i for i in shared if left <= i < right}:
            raise ValueError("incorrect shared loss in mixer region")
        return dict(both=len(both), system=len(system), microphone=len(mic), any_missing=len(system | mic))

    return dict(first=first, last=last, start=start, end=stop, **region(start, stop),
                before=region(0, start), after=region(stop, timing["frames"] * step))


def positions(text, row, shared):
    """Require exact mixer positions, without inferring raw packet delivery."""
    total = row["mix_frames"]
    inputs = {name: dict(missing=row[name]) for name in TRACKS}
    traces = mix_losses(text, inputs, row["both"], total, check_longest=False, allow_unclassified=True)
    if not traces or not all(traces[name]["complete"] for name in TRACKS):
        raise ValueError("incomplete mixer history")
    masks = [{i for span in traces[name]["spans"]
              for i in range(span["start"], span["start"] + span["frames"])} for name in TRACKS]
    if masks[0] & masks[1] != shared or len(shared) != row["both"]:
        raise ValueError("shared loss positions disagree with full mixer traces")
    return traces


def verify_recording(text, row, level, fps, seconds):
    from linux_encoder import verify_nice, verify_worker
    from stall_profile import shared_frames
    from video_modes import MODES

    timing = verify_worker(text, seconds, fps=fps)
    result = verify_nice(text, level, MODES[f"720p{fps}"], timing["frames"])
    total = row["mix_frames"]
    shared = shared_frames(text, total)
    if total != seconds * 48000:
        raise ValueError("inconsistent full recording duration")
    traces = positions(text, row, shared)
    result["traces"] = traces
    result["peak_work"] = overlap(traces, shared, timing, fps)
    result["timing"] = timing
    return result


def compact(row):
    schedule = row["schedule"]
    outer = schedule["extended"]["profiles"]
    take, native = row["standalone"], row["native"]
    timing = native["timing"]
    if (row["stage"] != "complete" or native["nice"] != row["nice"] or row["worker_nice"] != 0
            or take["pictures"] != 2 * row["fps"] or timing["frames"] != take["pictures"]
            or native["verified_pictures"] != take["pictures"] + row["fps"] // 30
            or take["segments"] != 3 or take["windows"] != 200):
        raise ValueError("incomplete or mismatched recording")
    for name in TRACKS:
        expected = [period_for(row, name)]
        if outer[name]["quanta"] != expected or schedule[name]["quanta"] != expected:
            raise ValueError("unexpected driver period")
    result = {k: row[k] for k in ("number", "fps", "nice", "period", "stage", "system", "microphone", "both",
                                   "repeats", "over", "peak_ms")}
    if "stages_ms" not in timing["residence"]:
        raise ValueError("missing residence stages")

    def stages(source):
        return dict(video=source["video_ms"], audio=source["audio_ms"], output=source["mux_ms"])

    result.update(levels=take["history"][0]["levels"],
                  capture=native["capture"], cycles=native["cycles"], dispatch=native["dispatch"],
                  slowest=dict(index=timing["slowest_index"], work_ms=timing["slowest_ms"],
                               stages_ms=stages(timing)),
                  window_stages_ms=stages(timing["windows"]), finalization=timing.get("finalization"),
                  any_missing=row["system"] + row["microphone"] - row["both"],
                  xruns=[outer[name]["xruns"] for name in TRACKS],
                  capture_wait_ns=sum(p[2] for p in schedule["worker"]),
                  measured_ns=sum(p[0] for p in schedule["worker"]),
                  verified_pictures=native["verified_pictures"], weak=take["weak"],
                  over_budget=timing["over_budget"], residence=timing["residence"],
                  p95_ms=timing["p95_upper_ms"], work_ms=timing["windows"]["peak_ms"],
                  encoder_wait_ns=timing["runqueue_wait_ns"]["peak_window"], peak_work=native["peak_work"])
    if "secondary_period" in row:
        result["secondary_period"] = row["secondary_period"]
    if "driver_mode" in row:
        result.update(driver_mode=row["driver_mode"], driver_roles=row["driver_roles"],
                      driver_steps=[outer[k]["step_frames"] for k in TRACKS],
                      irregular=[outer[k]["other_steps"] for k in TRACKS])
    if "reference_ms" in row:
        result.update(reference_ms=row["reference_ms"], pause=row.get("pause"))
    return result


def main():
    from pipewire_retry_recording import trial
    from probe_drivers import DriverClockError

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cli", type=Path)
    parser.add_argument("portal", type=Path)
    parser.add_argument("--fps", type=int, choices=(30, 60), required=True)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--compare-periods", action="store_true",
                       help="compare equal and mixed periods on separate audio drivers")
    modes.add_argument("--compare-drivers", action="store_true",
                       help="compare shared and split audio drivers at 128 frames and nice 0")
    modes.add_argument("--pause-reference", action="store_true",
                        help="separate controls and 55 ms pauses of the isolated recorder at nice 0")
    args = parser.parse_args()
    cli, portal = (p.resolve(strict=True) for p in (args.cli, args.portal))
    failed = False
    if args.compare_drivers or args.compare_periods:
        plans = driver_cases(args.fps, periods=args.compare_periods)
    else:
        plans = references(args.fps) if args.pause_reference else cases(args.fps)
    for plan in plans:
        row = dict(plan, stage="start", worker_nice=0)
        try:
            trial(cli, portal, args.fps, row, profile=True, standalone=True,
                  native_priority=(row["nice"], row["period"]))
            result = compact(row)
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError, KeyError, StopIteration) as error:
            failed = True
            reason = str(error)[:120]
            if isinstance(error, DriverClockError):
                reason += ", " + error.context
            result = dict(plan, stage=row["stage"], error=type(error).__name__, reason=reason)
        print(json.dumps(result, separators=(",", ":"), allow_nan=False), flush=True)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
