"""Check the synthetic Apple MP4, including the edit against raw AAC decode."""

import argparse
import array
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from macos_aac import RATE, check_pcm
from macos_h264 import PROFILES, check_pixels


def timing(summary, profile, require_hardware):
    report = re.fullmatch(
        rf"macOS MP4 {profile} hardware=(true|false) frames=30 input=48000 "
        r"packets=(\d+) leading=(\d+) padding=(\d+)", summary.strip())
    if not report or (require_hardware and report[1] != "true"):
        raise ValueError("Wrong macOS clip summary or acceleration")
    packets, leading, padding = map(int, report.groups()[1:])
    if leading > 8192 or padding >= 1024 or packets * 1024 != leading + RATE + padding:
        raise ValueError("AAC packet coverage differs from presentation")
    return packets, leading, padding


def tracks(streams, dimensions, packets):
    video, audio = streams
    for stream, count in [(video, 30), (audio, packets)]:
        if (stream["time_base"] != "1/48000" or stream["start_pts"] != 0
                or stream["duration_ts"] != RATE or int(stream["nb_frames"]) != count):
            raise ValueError("Unexpected MP4 timeline")
    if (video["codec_name"] != "h264" or video["pix_fmt"] != "yuv420p"
            or (video["width"], video["height"]) != dimensions
            or audio["codec_name"] != "aac" or audio["profile"] != "LC"
            or audio["sample_rate"] != "48000" or audio["channels"] != 2):
        raise ValueError("Unexpected video or audio format")


def compare_audio(raw, edited, leading, padding):
    # Stereo float32. A decoder may emit the final packet's padding beyond
    # the track duration. Compare every sample inside the declared window.
    if not RATE * 8 <= len(edited) <= (RATE + padding) * 8 or len(edited) % 8:
        raise ValueError("Unexpected audio decode length")
    if edited[:RATE * 8] != raw[leading * 8:(leading + RATE) * 8]:
        raise ValueError("MP4 edit presents the wrong AAC samples")
    samples = array.array("f", raw)
    if sys.byteorder != "little":
        samples.byteswap()
    check_pcm(samples, leading, padding, frames=RATE)


def verify(path, profile, summary, require_hardware):
    packets, leading, padding = timing(summary, profile, require_hardware)
    metadata = subprocess.check_output(
        ["ffprobe", "-v", "error", "-of", "json", "-show_streams", path], timeout=30)
    tracks(json.loads(metadata)["streams"], PROFILES[profile], packets)

    def decode(*options, ignore=False):
        return subprocess.check_output(
            ["ffmpeg", "-v", "error", "-nostdin", "-xerror", "-ignore_editlist",
             str(int(ignore)), "-i", path, *options, "pipe:1"], timeout=60)

    audio = ["-map", "0:a:0", "-f", "f32le"]
    compare_audio(decode(*audio, ignore=True), decode(*audio), leading, padding)
    pixels = decode("-map", "0:v:0", "-fps_mode", "passthrough",
                    "-pix_fmt", "yuv420p", "-f", "rawvideo")
    check_pixels(pixels, PROFILES[profile], 0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cli", type=Path)
    parser.add_argument("--require-hardware", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        for profile in PROFILES:
            out = Path(directory) / profile
            command = [args.cli.resolve(), "test-encode-macos", profile, out]
            if args.require_hardware:
                command.append("--require-hardware")
            summary = subprocess.check_output(command, text=True, timeout=90)
            path = out / "00001.mp4"
            if list(out.iterdir()) != [path]:
                raise ValueError("Expected one finalized MP4")
            verify(path, profile, summary, args.require_hardware)
            original = path.read_bytes()
            retry = subprocess.run(command, capture_output=True, timeout=30)
            if retry.returncode != 1 or path.read_bytes() != original or list(out.iterdir()) != [path]:
                raise ValueError("Existing clip changed")
            print(summary.strip(), "decoded and verified")


if __name__ == "__main__":
    main()
