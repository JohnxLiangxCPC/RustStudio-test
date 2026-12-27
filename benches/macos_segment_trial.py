"""Decode three synthetic macOS recording segments without capture permissions."""

import argparse
import array
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from macos_aac import check_pcm
from macos_h264 import PROFILES
from macos_segments import reconcile, verify
from segment_tools import stream_output


def check_video(stream, dimensions, start, frames):
    pixels = dimensions[0] * dimensions[1]
    for index in range(start, start + frames):
        for label, size, expected in (("Y", pixels, 32 + 20 * (index % 9)),
                                      ("U", pixels // 4, 72 + 12 * (index // 9)),
                                      ("V", pixels // 4, 168)):
            plane = stream.read(size)
            if len(plane) != size or plane.strip(bytes(range(expected - 4, expected + 5))):
                raise ValueError(f"Incorrect frame {index} plane {label}")
    if stream.read(1):
        raise ValueError("Extra decoded video")


def check_trial(directory, profile, report, require_hardware):
    result = verify(directory, 1, check_seeks=True)
    if result["verified_seeks"] != 11:
        raise ValueError("Expected 11 seek comparisons across three files")
    evidence = reconcile(report, result, require_hardware)
    if result["profile"] != profile or result["frames"] != 63 or result["segments"] != 3:
        raise ValueError("Wrong segment trial profile or duration")
    samples = array.array("f")
    for index, frames in enumerate((30, 30, 3)):
        path = directory / f"{index + 1:05}.mp4"
        command = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", path]
        video = command + ["-map", "0:v:0", "-fps_mode", "passthrough",
                           "-pix_fmt", "yuv420p", "-f", "rawvideo", "-"]
        with stream_output(video, text=False) as stream:
            check_video(stream, PROFILES[profile], index * 30, frames)
        audio = subprocess.check_output(
            command + ["-map", "0:a:0", "-f", "f32le", "-"], timeout=60)
        audible = frames * 1600 * 8
        if len(audio) % 8 or not audible <= len(audio) < audible + 1024 * 8:
            raise ValueError(f"Wrong stereo sample count in {path.name}")
        # FFmpeg applies the edit at the head but may emit the padded AAC tail.
        samples.frombytes(audio[:audible])
    if sys.byteorder != "little":
        samples.byteswap()
    check_pcm(samples, 0, 0, 63 * 1600)
    return evidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--require-hardware", action="store_true")
    args = parser.parse_args()
    try:
        with TemporaryDirectory() as temporary:
            for profile in PROFILES:
                directory = Path(temporary) / profile
                command = [args.binary.resolve(), "test-segments-macos", profile, directory]
                if args.require_hardware:
                    command.append("--require-hardware")
                report = subprocess.check_output(command, text=True, timeout=120)
                evidence = check_trial(directory, profile, report, args.require_hardware)
                if "reported_video_timing" not in evidence:
                    raise ValueError("Missing VideoToolbox timing for native segment trial")
                print(profile, evidence["reported_video_timing"])
                print(f"{profile} verified 63 frames and 100800 stereo samples and 11 seeks across 3 MP4s")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Segment trial failed ({error})\n")


if __name__ == "__main__":
    main()
