"""Exercise the local FFmpeg toolchain using RustStudio's synthetic source."""

import argparse
from array import array
import sys
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile

from av_sync import verify as measure_sync
from decoded_pair import compare_decoded
from gst_trace import HARDWARE_TYPES, encode_linux
from linux_encoder import verify_trial
from video_modes import MODES
from native_containers import check_native_files


def probe(path, *options):
    return json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", *options, "-of", "json", str(path)
    ]))


def check_flashes(luma, lead_in=0, *, fps=30, marker_shift=0):
    # Each decoded picture is area-averaged to a 16 x 9 grid.
    size = 16 * 9
    frames = 2 * fps + lead_in
    if len(luma) != frames * size:
        raise ValueError(f"expected {frames} frames including the lead-in")
    for frame in range(frames):
        pixels = luma[frame * size:(frame + 1) * size]
        white = frame - marker_shift in (lead_in, lead_in + fps)
        if (white and min(pixels) < 220) or (not white and max(pixels) > 32):
            raise ValueError(f"unexpected brightness at frame {frame}")


def check_aligned_pulses(samples, packets):
    # Both decoded channels must retain the initial transient and the
    # following pulse. Include the lead-in and the final AAC padding.
    if len(samples) != 2 * packets * 1024:
        raise ValueError("unexpected AAC decoder length")
    for channel in (0, 1):
        pcm = samples[channel::2]
        for second in (0, 1):
            start = 48000 * second
            end = start + 48000 if second == 0 else len(pcm)
            active = [i for i, value in enumerate(pcm[start:end]) if abs(value) >= 0.1]
            if (not active or abs(active[0] - 1600) > 8
                    or abs(active[-1] - 2079) > 8 or len(active) < 400):
                raise ValueError(f"misaligned pulse on channel {channel} at second {second}")


def check_pulse_levels(samples, first, name):
    """Report both seconds on both channels before failing a weak first marker."""
    if not all(map(math.isfinite, samples)):
        raise ValueError(f"{name}: non-finite decoded audio")
    failures = []
    for second in (0, 1):
        start = 2 * (first + second * 48000)
        for channel, side in enumerate(("left", "right")):
            signal = samples[start + channel:start + 96000:2]
            if len(signal) <= 1440:
                raise ValueError(f"{name}: incomplete audio window at second {second}")
            peak = max(map(abs, signal[:480]))
            quiet = max(map(abs, signal[1440:47000]))
            print(f"{name} {side} second={second} pulse={peak:.6f} quiet={quiet:.6f}")
            if peak < 0.1 or quiet > 0.02:
                failures.append(f"{side} at second {second}")
    if failures:
        raise ValueError(f"{name}: invalid audio pulse on " + ", ".join(failures))


def verify(path, *, flashes=False, lead_in=0, profile="720p30", marker_shift=0):
    metadata = probe(path, "-count_frames", "-show_streams")["streams"]
    if len(metadata) != 2:
        raise ValueError(f"{path.name}: expected two streams")
    video, audio = metadata
    mode = MODES[profile]
    frames = 2 * mode.fps + lead_in
    width, height = (mode.width, mode.height) if flashes else (224, 126)
    if (video["codec_name"], video["width"], video["height"], video["nb_read_frames"]) != (
            "h264", width, height, str(frames)):
        raise ValueError(f"{path.name}: invalid H.264 stream")
    if (audio["codec_name"], audio["sample_rate"], audio["channels"]) != ("aac", "48000", 2):
        raise ValueError(f"{path.name}: invalid AAC stream")
    # Decode the two tracks independently so a missing or silent track cannot pass.
    decode = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(path)]
    if flashes:
        check_flashes(subprocess.check_output(decode + [
            "-map", "0:v", "-fps_mode", "passthrough", "-vf", "scale=16:9:flags=area",
            "-pix_fmt", "gray", "-f", "rawvideo", "-"
        ]), lead_in, fps=mode.fps, marker_shift=marker_shift)
    else:
        rgb = subprocess.check_output(decode + [
            "-map", "0:v", "-fps_mode", "passthrough", "-pix_fmt", "rgb24", "-f", "rawvideo", "-"
        ])
        original = (path.parent / "input/video.rgb").read_bytes()
        frame_bytes = 224 * 126 * 3
        if len(rgb) != len(original):
            raise ValueError(f"{path.name}: wrong decoded frame count")
        # A per-frame bound prevents one missing flash being hidden by the mean.
        for offset in range(0, len(rgb), frame_bytes):
            end = offset + frame_bytes
            error = sum(abs(a - b) for a, b in zip(rgb[offset:end], original[offset:end]))
            if error / frame_bytes > 6:
                raise ValueError(f"{path.name}: excessive RGB error at frame {offset // frame_bytes}")

    samples = array("f", subprocess.check_output(decode + [
        "-map", "0:a", "-f", "f32le", "-"
    ]))
    if sys.byteorder != "little":
        samples.byteswap()
    # MP4 signals skip_samples, FLV keeps the AAC encoder delay.
    delay = round((float(video["start_time"]) - float(audio["start_time"])) * 48000)
    if not 0 <= delay <= 1100 or len(samples) < 2 * (delay + 96000):
        raise ValueError(f"{path.name}: unexpected audio duration or delay")
    check_pulse_levels(samples, delay + mode.step * (lead_in + marker_shift), path.name)
    if lead_in or marker_shift:
        check_aligned_pulses(samples, (frames * mode.step + 1023) // 1024)

    packets = probe(path, "-show_packets", "-show_data_hash", "sha256",
                    "-show_entries", "packet=stream_index,pts_time,dts_time,flags,data_hash")["packets"]
    streams = [[p for p in packets if p["stream_index"] == i] for i in (0, 1)]
    for stream in streams:
        if not stream or "K" not in stream[0]["flags"]:
            raise ValueError(f"{path.name}: missing initial key packet")
        for field in ("pts_time", "dts_time"):
            times = [float(p[field]) for p in stream]
            if any(b <= a for a, b in zip(times, times[1:])) or abs(times[-1] - times[0] - 2) > 0.05:
                raise ValueError(f"{path.name}: invalid {field}")
    if flashes:
        if [len(track) for track in streams] != [frames, (frames * mode.step + 1023) // 1024]:
            raise ValueError(f"{path.name}: unexpected packet counts")
        for track, step in zip(streams, (mode.step, 1024)):
            for index, packet in enumerate(track):
                for field in ("pts_time", "dts_time"):
                    if abs(float(packet[field]) - index * step / 48000) > 0.001:
                        raise ValueError(f"{path.name}: unexpected {field} at packet {index}")
    return streams


def compare(mp4, flv):
    # FLV timestamps are milliseconds and the muxer may shift negative AAC priming.
    shift = float(flv[0][0]["pts_time"]) - float(mp4[0][0]["pts_time"])
    for left, right in zip(mp4, flv, strict=True):
        for a, b in zip(left, right, strict=True):
            if a["data_hash"] != b["data_hash"] or ("K" in a["flags"]) != ("K" in b["flags"]):
                raise ValueError(f"packet mismatch {a} vs {b}")
            for field in ("pts_time", "dts_time"):
                if abs(float(b[field]) - float(a[field]) - shift) > 0.0011:
                    raise ValueError(f"packet {field} mismatch")


def without_plugins(env, root):
    # Hide system and user plugins only from this child. Never replace the
    # desktop registry when deliberately testing an empty installation.
    return dict(env, GST_PLUGIN_SYSTEM_PATH_1_0="", GST_PLUGIN_PATH_1_0="",
                GST_REGISTRY_1_0=str(root / "empty-registry.bin"),
                GST_REGISTRY=str(root / "empty-registry.bin"))


def check_missing_plugins(cli, root, require=None, *, profile="720p30"):
    env = without_plugins(os.environ, root)
    output = root / "unsupported"
    command = [cli, "test-encode-linux", output, "--profile", profile]
    if require:
        command.extend(["--require", require])
    expected = f"{require} is not registered by" if require else "GStreamer openh264enc"
    result = subprocess.run(command, env=env,
                            capture_output=True, text=True, timeout=10)
    if (result.returncode != 1 or output.exists() or result.stdout
            or expected not in result.stderr):
        raise ValueError(f"unexpected missing-plugin result: {result}")


def check_sync(directory, platform, *, fps=30):
    report = measure_sync(directory, platform, seconds=2, segment_seconds=300, fps=fps)
    for side in ("left", "right"):
        metrics = report["presentation"][side]
        print(f"Two-second {side} A/V offsets (audio minus picture) "
              f"{metrics['offset_ms']} ms, change {metrics['change_ms']} ms.")
    if not report["within_limits"]:
        raise ValueError("native pulse offsets or change exceeded sync limits")


def verify_native(output, backend, traced=None, *, profile="720p30", require=None, with_lead=False):
    mode = MODES[profile]
    lead_in = mode.linux_lead if backend == "linux" else 0
    # Windows moves the markers inside the existing 60 pictures. Linux adds
    # a codec lead to the duration, so count those pictures separately.
    marker_shift = int(with_lead)
    frames = 2 * mode.fps + lead_in
    check_native_files(output, (frames, (frames * mode.step + 1023) // 1024),
                       video_step=mode.step)
    tracks = []
    failures = []
    for name in ("00001.mp4", "shared.flv"):
        try:
            tracks.append(verify(output / name, flashes=True, lead_in=lead_in,
                                 profile=profile, marker_shift=marker_shift))
        except (ValueError, subprocess.CalledProcessError) as error:
            failures.append(f"{name} verification failed ({error})")
    if failures:
        raise ValueError(" | ".join(failures))
    mp4, flv = tracks
    compare(mp4, flv)
    check_sync(output, backend, fps=mode.fps)
    peak = compare_decoded(output / "00001.mp4", output / "shared.flv", lead_in, fps=mode.fps,
                           marker_shift=marker_shift, check_edge=backend == "linux" and not require and mode.height == 1080)
    print(f"Decoded YUV420P and stereo PCM match. Peak Y/U/V errors: {peak}.")
    if traced is not None:
        if traced != [len(track) for track in mp4]:
            raise ValueError("encoder output count differs from muxed packets")
        print(f"One {require or 'OpenH264'} and one VisualOn AAC encoder, one clean EOS per pipeline.")
    print(f"{backend.title()} synthetic MP4 and FLV matched {len(mp4[0])} video and {len(mp4[1])} audio packets.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cli", type=Path)
    native = parser.add_mutually_exclusive_group()
    native.add_argument("--windows", dest="backend", action="store_const", const="windows",
                        help="run the Windows synthetic Media Foundation diagnostic")
    native.add_argument("--linux", dest="backend", action="store_const", const="linux",
                        help="run the Linux synthetic GStreamer diagnostic")
    parser.add_argument("--with-lead", action="store_true",
                        help="move Windows markers one picture later without extending the two-second trial")
    parser.add_argument("--require-clean-openh264", action="store_true",
                        help="also reject the legacy OpenH264 EOS diagnostic on Linux")
    parser.add_argument("--profile", choices=MODES, help="Linux recording profile (default 720p30)")
    parser.add_argument("--require", choices=HARDWARE_TYPES,
                        help="require this Linux hardware encoder without software fallback")
    args = parser.parse_args()
    if args.with_lead and args.backend != "windows":
        parser.error("--with-lead requires --windows")
    if args.require and (args.backend != "linux" or args.require_clean_openh264):
        parser.error("--require needs --linux and cannot be combined with --require-clean-openh264")
    if args.profile and args.backend != "linux":
        parser.error("--profile requires --linux")
    profile = args.profile or "720p30"
    if args.require_clean_openh264 and args.backend != "linux":
        parser.error("--require-clean-openh264 requires --linux")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        if args.backend:
            output = root / "native"
            traced = None
            if args.backend == "linux":
                check_missing_plugins(args.cli.resolve(), root, args.require, profile=profile)
                traced, report = encode_linux(
                    args.cli.resolve(), output, root / "stats.log",
                    require_clean=args.require_clean_openh264, profile=profile, require=args.require)
                verify_trial(report, MODES[profile].fps, args.require)
            else:
                command = [args.cli.resolve(), "test-encode-windows", output]
                if args.with_lead:
                    command.append("--with-lead")
                subprocess.run(command, check=True)
            verify_native(output, args.backend, traced, profile=profile, require=args.require, with_lead=args.with_lead)
            return
        subprocess.run([args.cli.resolve(), "mock", root / "input"], check=True)
        subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-xerror",
            "-f", "rawvideo", "-pixel_format", "rgb24", "-video_size", "224x126",
            "-framerate", "30", "-i", "input/video.rgb",
            "-f", "f32le", "-sample_rate", "48000", "-ch_layout", "stereo", "-i", "input/audio.f32le",
            "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-bf", "0", "-g", "30", "-c:a", "aac", "-flags", "+global_header",
            "-f", "tee", "[f=mp4]test.mp4|[f=flv]test.flv",
        ], cwd=root, check=True)
        mp4 = verify(root / "test.mp4")
        flv = verify(root / "test.flv")
        compare(mp4, flv)
        print(f"MP4 and FLV decoded. Matched {len(mp4[0])} video and {len(mp4[1])} audio packets.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"media_probe: {error}")
