"""Independently decode the synthetic VideoToolbox stream and its second IDR."""

import argparse
import json
from pathlib import Path
import re
import subprocess
import tempfile

PROFILES = {"720p30": (1280, 720), "1080p30": (1920, 1080)}
FRAMES = 30


def check_summary(summary, profile, size, require_hardware):
    match = re.fullmatch(
        rf"VideoToolbox H\.264 {profile} Annex B, hardware=(true|false) frames=30 bytes=(\d+)",
        summary.strip(),
    )
    if not match or int(match[2]) != size or not 0 < size <= 16 * 1024 * 1024:
        raise ValueError("Incorrect H.264 trial summary or size")
    if require_hardware and match[1] != "true":
        raise ValueError("Expected hardware encoding")


def restart_offset(frames, size, dimensions):
    if len(frames) != FRAMES:
        raise ValueError("Expected exactly 30 decoded frames")
    previous = -1
    for index, frame in enumerate(frames):
        offset = int(frame["pkt_pos"])
        if not previous < offset < size or (index == 0 and offset != 0):
            raise ValueError("Missing or reordered access unit")
        previous = offset
        if ((frame["width"], frame["height"]) != dimensions
                or frame["pix_fmt"] != "yuv420p" or frame["pict_type"] not in ("I", "P")):
            raise ValueError(f"Unexpected video format or picture type on frame {index}")
        if index in (0, 15) and (frame["pict_type"] != "I" or not frame["key_frame"]):
            raise ValueError(f"Missing random access point at {index}")
    return int(frames[15]["pkt_pos"])


def check_pixels(data, dimensions, start):
    width, height = dimensions
    pixels = width * height
    if len(data) != (FRAMES - start) * pixels * 3 // 2:
        raise ValueError("Unexpected decoded length")
    offset = 0
    for index in range(start, FRAMES):
        for label, length, expected in (("Y", pixels, 32 + 6 * index),
                                        ("U", pixels // 4, 88), ("V", pixels // 4, 168)):
            plane = data[offset:offset + length]
            # Per-pixel checks catch edge corruption, wrong stride and swapped UV.
            if plane.strip(bytes(range(expected - 4, expected + 5))):
                raise ValueError(f"Frame {index} plane {label} differs by more than four levels")
            offset += length


def decode(path, dimensions):
    frames = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "frame=pkt_pos,width,height,pix_fmt,key_frame,pict_type", "-of", "json", path],
        check=True, stdout=subprocess.PIPE, timeout=60,
    )
    stream = path.read_bytes()
    restart = restart_offset(json.loads(frames.stdout)["frames"], len(stream), dimensions)
    for index, offset in [(0, 0), (15, restart)]:
        # Each decoder starts without prior reference pictures or parameter sets.
        result = subprocess.run(
            ["ffmpeg", "-v", "error", "-xerror", "-f", "h264", "-i", "pipe:0",
             "-fps_mode", "passthrough", "-pix_fmt", "yuv420p", "-f", "rawvideo", "pipe:1"],
            input=stream[offset:], stdout=subprocess.PIPE, check=True, timeout=60,
        )
        check_pixels(result.stdout, dimensions, index)
        del result


# Refusal is evidence of enforcement only in a paired policy check.
# An explicit --require-hardware trial must always produce a hardware stream.
REFUSALS = {
    "VideoToolbox create H.264 session failed (OSStatus -12908).": "encoder not found",
    "VideoToolbox create H.264 session failed (OSStatus -12915).": "encoder unavailable",
    "VideoToolbox cannot confirm required hardware acceleration (OSStatus -12900).": "status unsupported",
    "VideoToolbox did not use hardware acceleration.": "software rejected",
}


def trial(cli, profile, *, require_hardware=False, allow_refusal=False):
    if allow_refusal and not require_hardware:
        raise ValueError("Only a hardware request can be refused")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        path = root / f"{profile}.h264"
        command = [cli, "test-h264-macos", profile, path]
        if require_hardware:
            command.append("--require-hardware")
        output = subprocess.run(command, text=True, capture_output=True, timeout=90)
        if output.returncode:
            message = output.stderr.strip()
            if (allow_refusal and output.returncode == 1 and not output.stdout
                    and message.startswith("test-h264-macos: ") and not any(root.iterdir())):
                reason = REFUSALS.get(message.removeprefix("test-h264-macos: "))
                if reason:
                    return f"{profile} hardware request refused ({reason}), no files created"
            raise ValueError(f"{profile} H.264 trial failed ({message})")
        if list(root.iterdir()) != [path] or not path.is_file() or path.is_symlink():
            raise ValueError("Expected one regular H.264 stream")
        check_summary(output.stdout, profile, path.stat().st_size, require_hardware)
        decode(path, PROFILES[profile])
        original = path.read_bytes()
        retry = subprocess.run(command, capture_output=True, timeout=30)
        if (retry.returncode != 1 or retry.stdout or list(root.iterdir()) != [path]
                or path.is_symlink() or path.read_bytes() != original):
            raise ValueError("H.264 file was not protected against replacement")
        return output.stdout.strip() + " full stream and independent second half decoded"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cli", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--require-hardware", action="store_true")
    mode.add_argument("--check-hardware-policy", action="store_true",
                      help="test default encoding and require hardware or a clean, explicit refusal")
    args = parser.parse_args()
    cli = args.cli.resolve()
    for profile in PROFILES:
        print(trial(cli, profile, require_hardware=args.require_hardware), flush=True)
        if args.check_hardware_policy:
            print(trial(cli, profile, require_hardware=True, allow_refusal=True), flush=True)


if __name__ == "__main__":
    main()
