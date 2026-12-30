"""Stop private Linux capture while a new one-second MP4 segment is open."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import time

from linux_segments import reconcile
from segment_tools import check_stop, verify_stop
from windows_segments import verify as verify_tracks
from video_modes import MODES


def check_request(row, fps):
    if (set(row) != {"profile", "stop_cut", "delay_ms", "stage"}
            or row["profile"] not in MODES or MODES[row["profile"]].fps != fps
            or type(row["stop_cut"]) is not int or row["stop_cut"] not in (1, 2)
            or type(row["delay_ms"]) is not int or not 0 <= row["delay_ms"] <= 500):
        raise ValueError("expected an isolated first or second cut and 0..500 ms delay")


def prefix(folder, count, *, stopped=False):
    paths = {folder / f"{n:05d}.mp4" for n in range(1, count + 1)}
    suffix = ".mp4" if stopped else ".partial.mp4"
    current = folder / f"{count+1:05d}{suffix}"
    expected = paths | {current}
    if set(folder.iterdir()) != expected or any(p.is_symlink() or not p.is_file() for p in expected):
        raise ValueError("unexpected MP4 inventory around stop")
    return [hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(paths)]


def reconcile_cut(profile, cut, text, segments, submitted):
    mode = MODES[profile]
    if "cmInitParaError" in text or "[OpenH264]" in text and "Error:" in text:
        raise ValueError("unexpected OpenH264 diagnostic during stop")
    video = [s["video_packets"] for s in segments]
    audio = [s["audio_packets"] for s in segments]
    if (len(video) != cut + 1 or video[:-1] != [mode.fps] * cut or not 0 < video[-1] < mode.fps
            or sum(video) != submitted + mode.linux_lead or any(n <= 0 for n in audio)):
        raise ValueError("expected confirmed whole seconds and one short final file")
    # A file owns packets starting before the cut. Rounding each file
    # independently would silently add one AAC packet at some rotations.
    carry = []
    delta = 0
    for pictures, packets in zip(video, audio):
        delta += packets * 1024 - pictures * mode.step
        if not 0 <= delta < 1024:
            raise ValueError("AAC does not cover the submitted video timeline")
        carry.append(delta)
    result = dict(profile=profile, captured_frames=submitted, frames=sum(video),
                  segments=len(video), interrupted=False, video_frames_by_file=video,
                  audio_packets_by_file=audio, aac_carry_frames=carry)
    result.update(reconcile(text, result))
    check_stop(result)
    if result["reported_encoder"] != "openh264enc" or "reported_source_pictures" not in result:
        raise ValueError("missing OpenH264 source picture evidence")
    return result


def stop_and_verify(row, folder, proc, log, wait, inspect):
    cut = row["stop_cut"]
    row["stage"] = "rotate"
    wait(lambda: (folder / f"{cut:05d}.mp4").is_file()
         and (folder / f"{cut+1:05d}.partial.mp4").is_file())
    observed = time.monotonic_ns()
    saved = prefix(folder, cut)
    time.sleep(row["delay_ms"] / 1000)
    row["stage"] = "stop"
    sent = time.monotonic_ns()
    proc.stdin.write(b"\n")
    proc.stdin.flush()
    status = proc.wait(timeout=10)
    elapsed = time.monotonic_ns() - sent
    if status:
        raise ValueError(f"recorder failed after stop with exit {status}")
    if prefix(folder, cut, stopped=True) != saved:
        raise ValueError("published prefix changed after stop")
    row["stage"] = "decode"
    log.seek(0)
    text = log.read()
    matches = re.findall(r"^Source pictures: (\d+) submitted,", text, re.M)
    if len(matches) != 1:
        raise ValueError("expected one source picture report")
    submitted = int(matches[0])
    counts = []

    def decoded(segments, lengths, separate, continuous):
        if counts or len(separate) != len(continuous) or len(continuous) != 2 * sum(lengths):
            raise ValueError("independent and continuous stereo lengths disagree")
        counts.extend(segments)

    review = inspect(folder, MODES[row["profile"]].fps, submitted, on_decode=decoded)
    result = reconcile_cut(row["profile"], cut, text, counts, submitted)
    verify_stop(result, elapsed)
    if row["profile"] == "720p30":
        from linux_cut_pattern import timing
        result["capture"] = timing(text, submitted)
    tracks = verify_tracks(folder, 1, profile=row["profile"], check_seeks=True,
                           lead_frames=MODES[row["profile"]].linux_lead,
                           include_audio_counts=True, include_video_counts=True)
    for field in ("video_frames_by_file", "audio_packets_by_file"):
        if tracks[field] != result[field]:
            raise ValueError("packet counts disagree with independently decoded MP4 tracks")
    row.update(result, verified_seeks=tracks["verified_seeks"],
               prefix_sha256=saved, weak_windows=review["weak"], windows=review["windows"],
               observed_to_request_us=(sent - observed) // 1000, request_to_exit_us=(elapsed + 999) // 1000)


def run(cli, portal, profile, cut, delay, *, pattern=None, omit=False):
    from pipewire_retry_recording import trial
    row = dict(profile=profile, stop_cut=cut, delay_ms=delay)
    if omit and not pattern or pattern and (profile != "720p30" or cut != 1):
        raise ValueError("controlled omissions require a marked 720p30 source and first cut")
    option = (pattern.resolve(strict=True), omit) if pattern else None
    trial(cli.resolve(strict=True), portal.resolve(strict=True), MODES[profile].fps, row, stop_pattern=option)
    if row["stage"] != "complete":
        raise ValueError("stop trial did not complete")
    return row


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cli", type=Path)
    parser.add_argument("portal", type=Path)
    parser.add_argument("--profile", choices=MODES, default="720p30")
    parser.add_argument("--cut", type=int, choices=(1, 2), default=1)
    parser.add_argument("--delay-ms", type=int, default=0)
    parser.add_argument("--pattern", type=Path, help="test-only pipewire_pattern binary for 720p30 cut 1")
    parser.add_argument("--omit", action="store_true", help="withhold marked source slots 14 and 29")
    args = parser.parse_args()
    print(json.dumps(run(args.cli, args.portal, args.profile, args.cut, args.delay_ms,
                         pattern=args.pattern, omit=args.omit)))
