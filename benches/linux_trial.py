"""Check the one-flash-per-second Linux offline trial in each output container."""
import argparse
import json
from pathlib import Path

from av_markers import Flashes, Pulses, RATE, channel_metrics
from av_sync import decode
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


def inspect(path, mode, seconds):
    frames = seconds * mode.fps + mode.linux_lead
    units = (frames * mode.step + 1023) // 1024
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
    flashes = Flashes(seconds, step=mode.step)
    channels = [Pulses(seconds), Pulses(seconds)]
    decode(path, flashes, channels, frames, units * 1024, 0)
    peaks = markers(seconds, flashes.onsets, [ch.finish() for ch in channels])
    return tracks, peaks


def verify(directory, profile, seconds):
    mode = MODES[profile]
    mp4, first = inspect(directory / "00001.mp4", mode, seconds)
    flv, second = inspect(directory / "shared.flv", mode, seconds)
    compare(mp4, flv)
    return dict(profile=profile, seconds=seconds, video=len(mp4[0]), audio=len(mp4[1]),
                pulses_per_channel=seconds, mp4_peak_ms=first, flv_peak_ms=second)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--profile", choices=MODES, default="720p30")
    parser.add_argument("--seconds", type=int, choices=range(1, 61), default=2, metavar="1..60")
    args = parser.parse_args()
    print(json.dumps(verify(args.directory.resolve(), args.profile, args.seconds)))
