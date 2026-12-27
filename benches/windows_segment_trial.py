"""Decode a three-part Windows Media Foundation trial without using devices."""

import argparse
from array import array
import json
import math
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

import seek_frames
import windows_segments
from windows_segments import Part
from macos_aac import check_pcm
from macos_h264 import PROFILES
from macos_segment_trial import check_video
from segment_tools import stream_output
from native_containers import check_mp4
from recording_content import check_boundaries, check_timeline


def check_part(info, profile, frames, packets):
    video, audio = info["streams"]
    if ((video["codec_name"], video["pix_fmt"]) != ("h264", "yuv420p")
            or (video["width"], video["height"]) != PROFILES[profile]
            or (audio["codec_name"], audio["profile"], audio["channels"], audio["sample_rate"])
            != ("aac", "LC", 2, "48000")):
        raise ValueError("Incorrect recording profile")
    for stream, duration in ((video, frames * 1600), (audio, packets * 1024)):
        if stream["start_pts"] != 0 or stream["duration_ts"] != duration:
            raise ValueError("Incorrect local track duration or origin")
    segment = dict(video_packets=frames, audio_packets=packets)
    check_timeline(info, segment)
    first = next(p for p in info["packets"] if p["stream_index"] == 0)
    if "K" not in first["flags"]:
        raise ValueError("Segment does not start with a key picture")
    return segment


def check_audio(samples, packets, padding):
    # Whole AAC packets stay in the file where they start. A fresh decoder
    # has no overlap history for the first block. Check its length and sample
    # validity, then verify phase on both channels up to the final padding.
    if len(samples) != 2 * packets * 1024 or not all(map(math.isfinite, samples)):
        raise ValueError("Bad decoded stereo length or samples")
    # 1024 is a multiple of both tone periods (64 and 32 samples).
    check_pcm(samples, 1024, padding, packets * 1024 - 1024 - padding)


def verify(directory, profile, interrupted=False):
    entries = sorted(directory.iterdir())
    count = len(entries) - 1 if interrupted else 3
    paths = [directory / f"{i:05}.mp4" for i in range(1, count + 1)]
    expected = paths
    if interrupted:
        if count not in (1, 2):
            raise ValueError("Expected one or two completed files and one partial file")
        expected = paths + [directory / f"{count + 1:05}.partial.mp4"]
    if entries != expected or any(p.is_symlink() or not p.is_file() for p in entries):
        if interrupted:
            raise ValueError("Unexpected interrupted trial inventory")
        raise ValueError("Expected exactly three published MP4 files")
    segments = []
    start = 0
    for path, frames, packets, padding in zip(paths, (30, 30, 3), (47, 47, 5), (0, 0, 576)):
        check_mp4(path.read_bytes())
        info = json.loads(subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_streams", "-show_packets", "-of", "json", path],
            timeout=60))
        if not start:
            audio = info["streams"][1]
            edited = audio["duration_ts"] != int(audio["nb_frames"]) * 1024
            if edited:
                result = windows_segments.verify(directory, 1, interrupted, profile=profile,
                                                 check_seeks=True, include_video_counts=True)
                if (result.get("aac_leading_frames") != 1024
                        or result["video_frames_by_file"] != [30, 30, 3][:count]
                        or result["audio_packets"] != 1 + sum([47, 47, 5][:count])
                        or result["verified_seeks"] != (4, 8, 11)[count - 1]):
                    raise ValueError("Unexpected edited trial coverage")
        if not edited:
            segments.append(check_part(info, profile, frames, packets))
        command = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", path]
        with stream_output(command + ["-map", "0:v:0", "-fps_mode", "passthrough",
                                      "-pix_fmt", "yuv420p", "-f", "rawvideo", "-"],
                           text=False) as stream:
            check_video(stream, PROFILES[profile], start, frames)
        start += frames
        samples = array("f", subprocess.check_output(
            command + ["-map", "0:a:0", "-f", "f32le", "-"], timeout=60))
        if sys.byteorder != "little":
            samples.byteswap()
        if edited:
            audible = frames * 1600
            if (len(samples) % 2 or not audible <= len(samples) // 2 < audible + 1024
                    or not all(map(math.isfinite, samples))):
                raise ValueError("Bad edited stereo length or samples")
            check_pcm(samples[:2 * audible], 0, 0, audible)
        else:
            check_audio(samples, packets, padding)
            seek_frames.check(path, Part(profile, frames, packets), edited=False)
    if not edited:
        check_boundaries(segments)
    return edited


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="mode", required=True)
    run = commands.add_parser("run", help="generate and verify both profiles on Windows")
    run.add_argument("cli", type=Path)
    check = commands.add_parser("check", help="inspect an existing trial directory")
    check.add_argument("profile", choices=PROFILES)
    check.add_argument("directory", type=Path)
    check.add_argument("--interrupted", action="store_true")
    args = parser.parse_args()
    try:
        if args.mode == "check":
            verify(args.directory, args.profile, args.interrupted)
            print(f"{args.profile} verified published trial segments")
            return
        with TemporaryDirectory() as tmp:
            for profile in PROFILES:
                directory = Path(tmp) / profile
                report = subprocess.check_output(
                    [args.cli.resolve(), "test-segments-windows", profile, directory],
                    text=True, timeout=120)
                if report.strip() != f"Media Foundation {profile} frames=63 segments=3":
                    raise ValueError("Unexpected segment trial summary")
                if not verify(directory, profile):
                    raise ValueError("Expected Windows MP4 presentation edits")
                print(f"{profile} verified 63 pictures and 100 unique AAC packets and 11 seeks across three MP4s")
    except (OSError, KeyError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Windows segment trial failed ({error})\n")


if __name__ == "__main__":
    main()
