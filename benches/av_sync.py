"""Measure sync from numbered RustStudio MP4s of a controlled flash/pulse signal."""

import argparse
from bisect import bisect_right
import json
from pathlib import Path
import subprocess
import sys

import macos_segments
import windows_segments
from av_markers import RATE, GRID, Flashes, Pulses, add_stereo, schedule, score
from video_modes import MODES
from segment_tools import inventory, joined_aac, stream_output


class Timeline:
    """Keep the picture clock separate from complete AAC packet lengths."""

    def __init__(self, platform, seconds, segment_seconds, *, fps=30, aac_edits=False):
        if fps != 30 and (fps != 60 or platform != "linux"):
            raise ValueError("60 fps is only available for Linux diagnostics")
        self.step = RATE // fps
        self.platform = platform
        if aac_edits and platform != "linux":
            raise ValueError("--aac-edits requires Linux recordings")
        self.edited = platform == "macos" or aac_edits
        self.edits = []
        self.interval = segment_seconds * fps
        self.target = seconds * fps + (1600 // self.step if platform == "linux" else 0)
        self.profile = None
        self.previous = None
        self.frames = self.samples = self.leading = 0
        self.starts = []
        self.excess = []

    def append(self, part, final):
        if part.profile not in MODES or MODES[part.profile].step != self.step:
            raise ValueError("unexpected video mode")
        if self.profile is None:
            self.profile = part.profile
        if part.profile != self.profile or self.frames + part.frames > self.target:
            raise ValueError("changed profile or excess recording duration")
        if not final and part.frames < self.interval:
            raise ValueError("segment ended before requested cut")
        duration = part.frames * self.step
        if self.platform == "windows":
            windows_segments.check_edit(part, self.previous)
            self.edited = hasattr(part, "leading")
        elif self.platform == "linux":
            if self.edited != hasattr(part, "leading"):
                raise ValueError("Linux audio edit policy differs from --aac-edits")
            if self.edited:
                windows_segments.check_edit(part, self.previous, linux_edits=True)
                if part.packets * 1024 != part.leading + duration + part.padding or not 0 <= part.padding < 1024:
                    raise ValueError("incorrect Linux AAC coverage")
                self.edits.append(dict(start=self.samples, frames=duration, leading=part.leading,
                                       padding=part.padding))
        if self.edited:
            if self.previous is None:
                self.leading = part.leading
            if self.platform == "macos" and part.frames > self.interval:
                raise ValueError("late edited cut")
            if self.platform == "macos" and self.previous and (
                    part.prefix != self.previous.suffix or part.leading != 3072 - self.previous.padding):
                raise ValueError("invalid AAC history at cut")
            # The decoder already honors skip_samples at the front. Keep only
            # the edited presentation, discarding up to one trailing partial block.
            audible = duration
            padding = part.padding
        else:
            audible = part.packets * 1024
            padding = 0
            excess = self.samples + audible - (self.frames * self.step + duration)
            if not 0 <= excess < 1024:
                raise ValueError("discontinuous cumulative AAC coverage")
        self.starts.append(self.samples)
        self.excess.append(self.samples - self.frames * self.step)
        self.frames += part.frames
        self.samples += audible
        self.previous = part
        return audible, padding

    def presentation(self, onsets):
        # Each MP4 resets both tracks to zero. Express local player timestamps
        # on the common video axis, not on a concatenated PCM sample index.
        return [s - self.excess[bisect_right(self.starts, s) - 1] for s in onsets]


def decode_audio(stream, channels, audible, padding):
    decoded = 0
    for data in iter(lambda: stream.read(4 * 4800), b""):
        if len(data) % 4:
            raise ValueError("incomplete decoded stereo sample")
        keep = min(len(data) // 4, max(0, audible - decoded))
        add_stereo(channels, data[:keep * 4])
        decoded += len(data) // 4
        if decoded > audible + padding:
            raise ValueError("excess decoded audio")
    if decoded < audible:
        raise ValueError("short decoded audio")
    return decoded


class ComparedPulses(Pulses):
    """Defer a marker error while the decoder finishes validating the stream."""

    error = None

    def add(self, pcm):
        if self.error is None:
            try:
                super().add(pcm)
            except ValueError as error:
                self.error = str(error)


def compare_onsets(channels, expected, errors):
    onsets = []
    for side, channel in zip(("left", "right"), channels):
        if channel.error is not None:
            errors[side] = channel.error
            continue
        try:
            values = channel.finish()
        except ValueError as error:
            errors[side] = str(error)
            continue
        if len(values) != expected:
            errors[side] = f"expected {expected} pulses, found {len(values)}"
        onsets.append(values)
    return None if errors else onsets


def decode_joined(directory, files, timeline, channels):
    """Decode one packet sequence, applying only the first and last edits."""
    padding = timeline.previous.padding if timeline.edited else 0
    command = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-err_detect", "explode",
               "-f", "aac", "-i", "pipe:0", "-map", "0:a:0", "-f", "s16le", "-"]
    with joined_aac(directory, files, edited=timeline.edited, timeout=None) as packets:
        with stream_output(command, text=False, stdin=packets) as stream:
            skip = timeline.leading * 4
            if len(stream.read(skip)) != skip:
                raise ValueError("short AAC priming")
            decoded = decode_audio(stream, channels, timeline.samples, padding)
            if decoded != timeline.samples + padding:
                raise ValueError("incomplete final AAC packet")


def decode(path, video, channels, frames, audible, padding):
    command = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-err_detect", "explode",
               "-i", path]
    video_command = command + ["-map", "0:v:0", "-fps_mode", "passthrough",
                               "-vf", "crop=iw/2:ih/2,scale=16:9:flags=area",
                               "-pix_fmt", "gray", "-f", "rawvideo", "-"]
    start = video.frames
    with stream_output(video_command, text=False) as stream:
        for grid in iter(lambda: stream.read(GRID), b""):
            video.add(grid)
    if video.frames - start != frames:
        raise ValueError("unexpected decoded frame count")
    with stream_output(command + ["-map", "0:a:0", "-f", "s16le", "-"], text=False) as stream:
        decode_audio(stream, channels, audible, padding)


def verify(directory, platform, seconds, segment_seconds, *, fps=30, continuous_aac=False, aac_edits=False):
    markers = len(schedule(seconds))
    if platform not in ("linux", "windows", "macos") or not 1 <= segment_seconds <= 4294967295:
        raise ValueError("invalid platform or segment interval")
    files, _ = inventory(directory, interrupted=False)
    timeline = Timeline(platform, seconds, segment_seconds, fps=fps, aac_edits=aac_edits)
    video = Flashes(markers, step=timeline.step)
    detector = ComparedPulses if continuous_aac else Pulses
    channels = (detector(markers), detector(markers))
    for index, path in enumerate(files, 1):
        try:
            final = index == len(files)
            part = (macos_segments.inspect(path) if platform == "macos"
                    else windows_segments.inspect_packets(path, timeline.interval, fps=fps,
                                                          final_start=timeline.frames if final else None,
                                                          linux_edits=aac_edits))
            audible, padding = timeline.append(part, final)
            decode(path, video, channels, part.frames, audible, padding)
        except (KeyError, TypeError, OSError, ValueError, subprocess.SubprocessError) as error:
            raise ValueError(f"segment {index:05} failed ({error})") from error
    if timeline.frames != timeline.target:
        raise ValueError("incomplete recording duration")
    result = dict(platform=platform, seconds=seconds, profile=timeline.profile, segments=len(files),
                  frames=timeline.frames, markers=markers, presentation=None, continuous_tracks=None)
    if aac_edits:
        result["edits"] = timeline.edits
    if continuous_aac:
        single = (ComparedPulses(markers), ComparedPulses(markers))
        decode_joined(directory, files, timeline, single)
        errors = {"independent": {}, "continuous_aac": {}}
        audio = compare_onsets(channels, markers, errors["independent"])
        joined = compare_onsets(single, markers, errors["continuous_aac"])
        result.update(continuous_aac=None, decoder_shift_ticks=None)
        if any(errors.values()):
            result["pulse_errors"] = {k: v for k, v in errors.items() if v}
        if joined is not None:
            result["continuous_aac"] = score(seconds, video.onsets, *joined, step=timeline.step)
        if audio is not None and joined is not None:
            result["decoder_shift_ticks"] = {
                name: [a - b for a, b in zip(separate, together)]
                for name, separate, together in zip(("left", "right"), audio, joined)
            }
    else:
        audio = [c.finish() for c in channels]
    if audio is not None:
        result["presentation"] = score(seconds, video.onsets, *(timeline.presentation(a) for a in audio),
                                       step=timeline.step)
        result["continuous_tracks"] = score(seconds, video.onsets, *audio, step=timeline.step)
    clocks = ["presentation", "continuous_tracks"]
    if continuous_aac:
        clocks.append("continuous_aac")
    result["within_limits"] = all(result[k] is not None and result[k]["within_limits"] for k in clocks)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--platform", required=True, choices=("linux", "windows", "macos"))
    parser.add_argument("--seconds", type=int, required=True)
    parser.add_argument("--segment-seconds", type=int, default=300)
    parser.add_argument("--fps", type=int, choices=(30, 60), default=30)
    parser.add_argument("--aac-edits", action="store_true",
                        help="read Linux record-linux --aac-edits output with three AAC history packets")
    parser.add_argument("--continuous-aac", action="store_true",
                        help="also check original AAC packets with one decoder across all MP4s")
    args = parser.parse_args()
    try:
        result = verify(args.directory.resolve(), args.platform, args.seconds, args.segment_seconds,
                        fps=args.fps, continuous_aac=args.continuous_aac, aac_edits=args.aac_edits)
    except (OSError, ValueError) as error:
        print(f"Sync check failed ({error})", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return int(not result["within_limits"])


if __name__ == "__main__":
    sys.exit(main())
