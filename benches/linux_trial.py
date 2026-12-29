"""Check the one-flash-per-second Linux offline trial in each output container."""
import argparse
import json
from pathlib import Path

from av_markers import Flashes, Pulses, RATE, channel_metrics
from av_sync import Timeline, decode
from windows_segments import inspect_packets
from media_probe import compare, probe
from video_modes import MODES


def markers(seconds, flashes, channels):
    grid = [1600 + i * RATE for i in range(seconds)]
    if flashes != grid or len(channels) != 2:
        raise ValueError("unexpected flash positions or channel count")
    result = []
    for pulses in channels:
        offsets = [p - v for p, v in zip(pulses, grid, strict=True)]
        if any(abs(n) > 8 for n in offsets):
            raise ValueError("audio marker outside eight-sample tolerance")
        result.append(channel_metrics(offsets)["peak_abs_ms"])
    return result


def tracks_for(path, mode, frames, units):
    streams = probe(path, "-show_streams")["streams"]
    video, audio = streams
    if (video["codec_name"], video["width"], video["height"]) != ("h264", mode.width, mode.height):
        raise ValueError("unexpected video profile")
    if (audio["codec_name"], audio["sample_rate"], audio["channels"]) != ("aac", "48000", 2):
        raise ValueError("unexpected audio format")
    packets = probe(path, "-show_packets", "-show_data_hash", "sha256", "-show_entries",
                    "packet=stream_index,pts_time,dts_time,flags,data_hash")["packets"]
    tracks = []
    for stream, count, step in zip(streams, (frames, units), (mode.step, 1024)):
        track = [p for p in packets if p["stream_index"] == stream["index"]]
        if len(track) != count or "K" not in track[0]["flags"]:
            raise ValueError("incomplete track or invalid start")
        for i, packet in enumerate(track):
            if any(not abs(float(packet[k]) - i * step / RATE) <= 0.001001
                   for k in ("pts_time", "dts_time")):
                raise ValueError(f"unexpected timestamp at packet {i}")
        tracks.append(track)
    return tracks


def append_tracks(joined, tracks, mode):
    # Local timestamps have already been checked. Add the actual previous
    # track durations independently, including whole AAC packets at cuts.
    for output, part, step in zip(joined, tracks, (mode.step, 1024), strict=True):
        start = len(output) * step / RATE
        for packet in part:
            output.append(dict(packet, pts_time=float(packet["pts_time"]) + start,
                               dts_time=float(packet["dts_time"]) + start))


def segments(directory):
    paths = sorted(directory.glob("*.mp4"))
    expected = [f"{n:05}.mp4" for n in range(1, len(paths)+1)]
    if not paths or [p.name for p in paths] != expected or any(directory.glob("*.partial.*")):
        raise ValueError("incomplete MP4 sequence")
    return paths


def verify(directory, profile, seconds, segment_seconds=300):
    mode = MODES[profile]
    if not 1 <= segment_seconds <= 4294967295:
        raise ValueError("invalid segment duration")
    timeline = Timeline("linux", seconds, segment_seconds, fps=mode.fps)
    flashes = Flashes(seconds, step=mode.step)
    channels = [Pulses(seconds), Pulses(seconds)]
    paths = segments(directory)
    mp4 = [[], []]
    lengths = []
    for index, path in enumerate(paths, 1):
        final = index == len(paths)
        part = inspect_packets(path, timeline.interval, fps=mode.fps,
                               final_start=timeline.frames if final else None)
        audible, padding = timeline.append(part, final)
        tracks = tracks_for(path, mode, part.frames, part.packets)
        append_tracks(mp4, tracks, mode)
        decode(path, flashes, channels, part.frames, audible, padding)
        lengths.append(part.frames)
    if timeline.frames != timeline.target:
        raise ValueError("wrong total video length")
    audio = [ch.finish() for ch in channels]
    first = markers(seconds, flashes.onsets, audio)
    local = [channel_metrics([a-v for a, v in zip(timeline.presentation(pulses),
                                                    flashes.onsets, strict=True)])
             for pulses in audio]
    if not all(m["within_80ms"] and m["within_30ms_change"] for m in local):
        raise ValueError("segment playback offset or change exceeded tolerance")
    flv_path = directory / "shared.flv"
    units = (timeline.target * mode.step + 1023) // 1024
    flv = tracks_for(flv_path, mode, timeline.target, units)
    compare(mp4, flv)
    flashes = Flashes(seconds, step=mode.step)
    channels = [Pulses(seconds), Pulses(seconds)]
    decode(flv_path, flashes, channels, timeline.target, units * 1024, 0)
    second = markers(seconds, flashes.onsets, [ch.finish() for ch in channels])
    return dict(profile=profile, seconds=seconds, video=len(mp4[0]), audio=len(mp4[1]),
                segments=lengths, local_peak_ms=[m["peak_abs_ms"] for m in local],
                pulses_per_channel=seconds, mp4_peak_ms=first, flv_peak_ms=second)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--profile", choices=MODES, default="720p30")
    parser.add_argument("--seconds", type=int, choices=range(1, 61), default=2, metavar="1..60")
    parser.add_argument("--segment-seconds", type=int, default=300)
    args = parser.parse_args()
    print(json.dumps(verify(args.directory.resolve(), args.profile, args.seconds, args.segment_seconds)))
