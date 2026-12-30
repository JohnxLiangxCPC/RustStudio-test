"""Compare edited Linux MP4 audio from two playback paths on the original timeline."""
from array import array
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile

from full_hd_gst import play
from linux_cut_audio import recovery_windows
from recording_content import LEAD_IN, SHORT


def mpv(path):
    # A fresh, isolated player for each file. Dump decoded samples instead of
    # opening an audio device. Inspect the negotiated format before unpacking.
    with tempfile.TemporaryDirectory() as directory:
        output = Path(directory) / "decoded.wav"
        command = ["mpv", "--no-config", "--load-scripts=no", "--no-video", "--audio-display=no",
                   "--msg-level=all=error", "--audio-channels=stereo", "--audio-samplerate=48000",
                   "--audio-format=float", "--ao=pcm", "--ao-pcm-waveheader=yes",
                   "--ao-pcm-file=" + str(output), "--", str(path.resolve(strict=True))]
        proc = subprocess.run(command, capture_output=True, text=True, timeout=30)
        if proc.returncode:
            message = (proc.stderr or proc.stdout).replace(directory, "<temp>").splitlines()
            raise ValueError(f"mpv exit {proc.returncode} {message[:2]}")
        info = subprocess.check_output([
            "ffprobe", "-v", "error", "-show_entries", "stream=codec_name,sample_rate,channels",
            "-of", "json", output], timeout=10)
        stream, = json.loads(info)["streams"]
        if (stream["sample_rate"] != "48000" or stream["channels"] != 2
                or stream["codec_name"] != "pcm_f32le"):
            raise ValueError(f"unexpected mpv PCM format {stream}")
        raw = subprocess.check_output([
            "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", output,
            "-map", "0:a:0", "-c:a", "copy", "-f", "f32le", "-"], timeout=10)
    samples = array("f", raw)
    if sys.byteorder != "little":
        samples.byteswap()
    return samples


def peaks(actual, reference, start, frames):
    left = 2 * start
    end = left + 2 * frames
    if start < 0 or frames <= 0 or end > min(len(actual), len(reference)):
        raise ValueError("incomplete stereo comparison")
    return [max(abs(actual[i] - reference[i]) for i in range(left + side, end, 2))
            for side in (0, 1)]


def compare(row, pcm, parts):
    """A raw join and an edit-length join share the same reference. Never realign."""
    first, second = row["edits"]
    lengths = [first["frames"], second["frames"]]
    cut = lengths[0]
    carried = first["padding"]
    reference = pcm["continuous"]
    if (cut != row["audio_trace"]["restart"] + LEAD_IN
            or cut + carried != row["audio_packets_by_file"][0] * 1024
            or not 0 < carried < 1024 or second["leading"] != 3072 - carried
            or sum(lengths) != row["captured_frames"] * 1600 + LEAD_IN
            or len(reference) != 2 * (sum(lengths) + second["padding"])
            or not all(map(math.isfinite, reference))):
        raise ValueError("invalid reference for a first edited cut")

    raw = array("f")
    presented = array("f")
    files = []
    for i, (samples, length) in enumerate(zip(parts, lengths, strict=True)):
        if (len(samples) % 2 or not length <= len(samples) // 2 <= length + row["edits"][i]["padding"]
                or not all(map(math.isfinite, samples))):
            raise ValueError(f"invalid playback at file {i+1}: {len(samples)//2} frames for {length}")
        start = len(presented) // 2
        raw.extend(samples)
        presented.extend(samples[:2 * length])
        files.append(dict(frames=len(samples) // 2, extra=len(samples) // 2 - length,
                          peak=peaks(presented, reference, start, length)))
    if max(max(f["peak"]) for f in files) > .001:
        raise ValueError(f"edited playback differs from continuous audio {files}")

    recovery = recovery_windows(row, row["audio_trace"], dict(independent=presented, continuous=reference))
    checks = []
    for actual, expected in zip(recovery, row["audio_trace"]["recovery"], strict=True):
        if actual["end"] != expected["end"] or actual["continuous"] != expected["continuous"]:
            raise ValueError("changed playback recovery reference")
        checks.append(dict(end=actual["end"], peak=actual.get("peak_difference"),
                           delay=actual["independent"]["delay"]))
    return dict(files=files, carried=carried, carried_peak=peaks(presented, reference, cut, carried),
                first_window_peak=peaks(presented, reference, cut, SHORT),
                raw_first_window_peak=peaks(raw, reference, cut, SHORT), recovery=checks)


def playback(folder, row, pcm):
    return {name: compare(row, pcm, (reader(folder / f"{n:05d}.mp4") for n in (1, 2)))
            for name, reader in (("mpv", mpv), ("gstreamer_avdec_aac", play))}
