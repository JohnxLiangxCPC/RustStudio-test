"""Verify RustStudio macOS MP4 segments independently, without opening devices."""

import argparse
from collections import deque
from dataclasses import dataclass
import json
from pathlib import Path
import re
import subprocess

import seek_frames
from audio_gaps import file_ranges, incomplete_gap, shared_gap, shared_loss_totals
from macos_h264 import PROFILES
from segment_tools import check_stop, inventory, packet_rows, reconcile_failure, source_pictures, stop_timing, stream_output


@dataclass(frozen=True)
class Part:
    profile: str
    frames: int
    packets: int
    leading: int
    padding: int
    prefix: tuple
    suffix: tuple


def metadata(streams):
    video, audio = streams
    profile = next((name for name, size in PROFILES.items()
                    if size == (video["width"], video["height"])), None)
    frames, packets = (int(s["nb_frames"]) for s in streams)
    if (profile is None or frames <= 0 or packets <= 0
            or video["codec_name"] != "h264" or video["pix_fmt"] != "yuv420p"
            or audio["codec_name"] != "aac" or audio["profile"] != "LC"
            or audio["channels"] != 2 or audio["sample_rate"] != "48000"):
        raise ValueError("Invalid recording profile")
    for stream in streams:
        if (stream["start_pts"] != 0 or stream["time_base"] != "1/48000"
                or stream["duration_ts"] != frames * 1600):
            raise ValueError("Mismatched MP4 presentation window")
    return profile, frames, packets


def coded(rows, profile, frames, packets):
    counts = [0, 0]
    prefix = []
    suffix = deque(maxlen=3)
    leading = None
    for fields in packet_rows(rows):
        track = int(fields["stream_index"])
        pts = int(fields["pts"])
        if track not in (0, 1) or int(fields["dts"]) != pts:
            raise ValueError("Unexpected track or reordered packet")
        if track == 0:
            if counts[0] == 0 and "K" not in fields["flags"]:
                raise ValueError("Segment does not start with a keyframe")
            if pts != counts[0] * 1600:
                raise ValueError("Discontinuous video")
        else:
            if leading is None:
                leading = -pts
            if not 0 <= leading <= 8192 or pts != counts[1] * 1024 - leading:
                raise ValueError("Discontinuous audio or invalid edit")
            digest = fields["data_hash"]
            if not re.fullmatch(r"SHA256:[0-9a-f]{64}", digest):
                raise ValueError("Missing AAC packet digest")
            if counts[1] < 3:
                prefix.append(digest)
            suffix.append(digest)
        counts[track] += 1
    if counts != [frames, packets] or leading is None:
        raise ValueError("Missing encoded packets")
    padding = packets * 1024 - leading - frames * 1600
    if not 0 <= padding < 1024:
        raise ValueError("AAC coverage does not match the video duration")
    return Part(profile, frames, packets, leading, padding, tuple(prefix), tuple(suffix))


def decoded(rows, part):
    # FFmpeg emits one wrapped video frame or one decoded float PCM block
    # per line. Check sample positions and lengths without exporting media.
    ends = [0, 0]
    for row in rows:
        if row.startswith("#"):
            continue
        track, dts, pts, duration, size = map(int, row.split(",")[:5])
        if track not in (0, 1) or dts != pts or pts != ends[track] or duration <= 0:
            raise ValueError("Discontinuous decoded media")
        if (track == 0 and duration != 1) or (track == 1 and size != 8 * duration):
            raise ValueError("Invalid decoded frame size or duration")
        ends[track] += duration
    audible = part.frames * 1600
    if ends[0] != part.frames or not audible <= ends[1] <= audible + part.padding:
        raise ValueError("Missing decoded video or audio")


def inspect(path):
    metadata_json = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", path], timeout=60)
    info = metadata(json.loads(metadata_json)["streams"])
    with stream_output(["ffprobe", "-v", "error", "-show_packets", "-show_data_hash", "sha256",
                "-show_entries", "packet=stream_index,pts,dts,flags,data_hash:packet_side_data=",
                "-of", "compact=p=0", path]) as rows:
        part = coded(rows, *info)
    with stream_output(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", path,
                "-map", "0:v:0", "-map", "0:a:0", "-fps_mode", "passthrough",
                "-c:v", "wrapped_avframe", "-c:a", "pcm_f32le", "-f", "framecrc", "-"]) as rows:
        decoded(rows, part)
    return part


def verify(directory, seconds, interrupted=False, *, profile=None, expect_seconds=None,
           check_seeks=False, saved_frames=None, failure_report=None, include_video_counts=False):
    if failure_report is not None:
        interrupted = True
    if not 1 <= seconds <= 4294967295:
        raise ValueError("Expected a positive segment interval")
    if expect_seconds is not None and (interrupted or not 1 <= expect_seconds <= 4294967295 // 30):
        raise ValueError("Expected positive whole seconds for a complete recording")
    if saved_frames is not None and (interrupted or expect_seconds is not None or not 1 <= saved_frames <= 4294967295):
        raise ValueError("Expected a positive submitted frame count for a finalized prefix")
    files, partial = inventory(directory, interrupted)
    previous = None
    frames = packets = seeks = 0
    video_counts = []
    for index, path in enumerate(files):
        try:
            part = inspect(path)
            if profile is not None and part.profile != profile:
                raise ValueError(f"Expected {profile}, found {part.profile}")
            if part.frames > seconds * 30 or (
                    (index + 1 < len(files) or partial) and part.frames != seconds * 30):
                raise ValueError("Wrong segment duration")
            if previous and (part.profile != previous.profile or part.prefix != previous.suffix
                             or part.leading != 3072 - previous.padding):
                raise ValueError("Changed profile, AAC history or cut position")
            if check_seeks:
                seeks += len(seek_frames.check(path, part, edited=True))
        except (KeyError, ValueError, subprocess.SubprocessError, OSError) as error:
            raise ValueError(f"{path.name} failed verification ({error})") from error
        if not previous:
            leading = part.leading
        frames += part.frames
        if include_video_counts or failure_report is not None:
            video_counts.append(part.frames)
        packets += part.packets - (3 if previous else 0)
        previous = part
    if expect_seconds is not None and frames != 30 * expect_seconds:
        raise ValueError(f"Expected {30 * expect_seconds} pictures, found {frames}")
    result = dict(profile=previous.profile, frames=frames, packets=packets, leading=leading,
                  padding=previous.padding, segments=len(files), partial=partial is not None)
    if failure_report is not None:
        # Keep the existing boolean partial field in macOS JSON, but check
        # the exact filename from the directory against the failure.
        result["interrupted"] = True
        files_found = dict(result, partial=partial.name if partial else None, video_frames_by_file=video_counts)
        result.update(reconcile_failure(failure_report, files_found, platform="macOS"))
    if include_video_counts:
        result["video_frames_by_file"] = video_counts
    if saved_frames is not None:
        if frames != saved_frames:
            raise ValueError(f"Expected {saved_frames} saved pictures, found {frames}")
        result.update(interrupted=True, saved_frames=frames)
    if check_seeks:
        result["verified_seeks"] = seeks
    return result


def video_timing(text, result):
    """Check completed NV12 transfers and combined frame times against the files."""
    rows = [line for line in text.splitlines() if line.startswith("VideoToolbox")]
    if not rows:  # Recordings made before per-picture timing.
        return {}
    match = re.fullmatch(
        r"VideoToolbox frames=([0-9]+) nv12_bytes=([0-9]+) prepare_ns=([0-9]+) "
        r"encode_ns=([0-9]+) peak_ns=([0-9]+) over_budget=([0-9]+)", rows[0])
    if len(rows) != 1 or not match:
        raise ValueError("Expected a single valid VideoToolbox timing report")
    frames, copied, prepare, encode, peak, over = map(int, match.groups())
    width, height = PROFILES[result["profile"]]
    if frames != result["frames"] or not frames or copied != frames * width * height * 3 // 2:
        raise ValueError("VideoToolbox input copies disagree with decoded pictures")
    budget = 1_000_000_000 // 30
    # One picture must attain the peak. Each other late picture contributes
    # at least one ns over budget. Every on-time picture is capped by both.
    minimum = peak + max(over - 1, 0) * (budget + 1)
    maximum = over * peak + (frames - over) * min(peak, budget)
    if (over > frames or (peak > budget) != bool(over)
            or not minimum <= prepare + encode <= maximum):
        raise ValueError("Inconsistent VideoToolbox peak or over-budget count")
    return dict(reported_video_timing=dict(nv12_copies=frames, nv12_bytes=copied,
                                           prepare_ns=prepare, encode_ns=encode,
                                           peak_ns=peak, over_budget=over))


def reconcile(text, result, require_hardware=False):
    """Compare the single CLI completion line with independent file results."""
    saved = [line for line in text.splitlines() if line.startswith("Saved ")]
    if len(saved) != 1 or result["partial"]:
        raise ValueError("Expected one completion report and no unfinished file")
    match = re.fullmatch(
        r"Saved .+ (720p30|1080p30) hardware=(true|false) frames=(\d+) "
        r"packets=(\d+) leading=(\d+) padding=(\d+) segments=(\d+)", saved[0])
    if not match:
        raise ValueError("Invalid Saved report")
    if match[1] != result["profile"] or (require_hardware and match[2] != "true"):
        raise ValueError("Wrong profile or missing hardware acceleration")
    for name, value in zip(("frames", "packets", "leading", "padding", "segments"),
                           match.groups()[2:]):
        if result[name] != int(value):
            raise ValueError(f"File count or timing differs from Saved field {name}")
    return {**stop_timing(text), **source_pictures(text, result, platform="macOS"),
            **video_timing(text, result)}


def mix_evidence(text, result, seconds):
    """Project the longest host-mix interruption onto edited presentation time."""
    # Synthetic encoding trials and older host recordings lack this row.
    prefix = "Longest gap on one or both inputs"
    if not any(line.startswith(("Longest shared gap:", "Shared loss totals", prefix))
               for line in text.splitlines()):
        return {}

    def one(pattern):
        rows = re.findall(pattern, text, re.MULTILINE)
        if len(rows) != 1:
            raise ValueError("Expected one macOS mix and playout report")
        return tuple(map(int, rows[0]))

    total, both = one(r"^Limited mix: ([0-9]+) stereo frames at 48000 Hz, "
                      r"([0-9]+) missing on both inputs,")
    pictures, played, preroll, tail = one(
        r"^Host playout: ([0-9]+) frames at 30 fps, ([0-9]+) stereo frames, "
        r"[0-9]+ repeats, [0-9]+ unused pictures, max age [0-9]+\.[0-9]{3} ms, "
        r"([0-9]+) preroll and ([0-9]+) tail samples per channel\.$")
    if (pictures != result["frames"] or played != pictures * 1600
            or total != preroll + played + tail or both > total):
        raise ValueError("Host playout disagrees with mix or saved duration")

    evidence = dict(mixed_frames=total, preroll=preroll, tail=tail, both_missing_frames=both)
    gap = shared_gap(text, both, total)
    if pairs := shared_loss_totals(text, both, gap):
        evidence["shared_loss_totals"] = pairs

    def locate(interval_gap):
        # Leading and padding AAC edits have already been removed. The host
        # mixer can also have a prefix and suffix outside all published files.
        left = max(interval_gap["start"], preroll)
        right = min(interval_gap["start"] + interval_gap["frames"], preroll + played)
        files = []
        if left < right:
            interval = seconds * 48000
            lengths = (min(interval, played - base) for base in range(0, played, interval))
            files = file_ranges(lengths, left - preroll, right - left)
        return dict(interval_gap, files=files)

    if gap is not None:
        evidence["longest_shared_gap"] = locate(gap)
    if any(line.startswith(prefix) for line in text.splitlines()):
        counts = dict(both=both)
        longest = []
        for name, key in [("playback", "system"), ("microphone", "microphone")]:
            count, peak = one(rf"^{name} mix: ([0-9]+) missing frames .*?, longest ([0-9]+),")
            if peak > count or bool(peak) != bool(count):
                raise ValueError("Invalid host gap counters")
            counts[key] = count
            longest.append(peak)
        if combined := incomplete_gap(text, total, counts, gap, longest=longest):
            evidence["longest_incomplete_gap"] = locate(combined)
    return dict(reported_mix=evidence)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--segment-seconds", type=int, default=300)
    parser.add_argument("--profile", choices=PROFILES)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--expect-seconds", type=int, help="exact presented recording duration")
    mode.add_argument("--saved-frames", type=int, metavar="N",
                      help="require exactly N submitted pictures from an early save with no partial file")
    mode.add_argument("--interrupted", action="store_true",
                      help="verify published files only, allowing one trailing partial")
    mode.add_argument("--failure-report", type=Path, metavar="FILE",
                      help="match published files against one CLI stderr or Lite failure report")
    parser.add_argument("--report", type=Path, help="stdout from one successful recording")
    parser.add_argument("--require-hardware", action="store_true",
                        help="require hardware=true in the supplied recording report")
    parser.add_argument("--check-seeks", action="store_true",
                        help="compare fresh picture and audio seeks with sequential decoding")
    parser.add_argument("--check-stop", action="store_true",
                        help="require an explicit stop through final publication within five seconds")
    args = parser.parse_args()
    if args.check_stop and not args.report:
        parser.error("--check-stop needs --report")
    if (args.interrupted or args.saved_frames is not None or args.failure_report) and args.report:
        parser.error("--report requires a normally completed recording")
    if args.require_hardware and not args.report:
        parser.error("--require-hardware needs --report")
    try:
        result = verify(args.directory.resolve(), args.segment_seconds, args.interrupted,
                        profile=args.profile, expect_seconds=args.expect_seconds,
                        check_seeks=args.check_seeks, saved_frames=args.saved_frames,
                        failure_report=args.failure_report, include_video_counts=args.report is not None)
        if args.report:
            text = args.report.read_text(encoding="utf-8")
            result.update(reconcile(text, result, args.require_hardware))
            result.update(mix_evidence(text, result, args.segment_seconds))
            result.pop("video_frames_by_file")
        if args.check_stop:
            check_stop(result)
        print(json.dumps(result))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Verification failed ({error})\n")


if __name__ == "__main__":
    main()
