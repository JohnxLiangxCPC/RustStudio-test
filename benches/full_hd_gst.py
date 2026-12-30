"""Play each private Full HD MP4 with a fresh GStreamer AAC decoder."""
from array import array
import math
import subprocess
import sys

from recording_content import SHORT


def play(path):
    # Pass a fixed filename to the pipeline parser. The recording directory
    # may contain spaces or characters meaningful to gst-launch.
    result = subprocess.check_output([
        "gst-launch-1.0", "-q", "filesrc", "location="+path.name, "!", "qtdemux", "name=reader",
        "reader.audio_0", "!", "avdec_aac", "!", "audioconvert", "!",
        "audio/x-raw,format=F32LE,layout=interleaved,rate=48000,channels=2", "!",
        "fdsink", "fd=1", "sync=false"], cwd=path.parent, timeout=30)
    samples = array("f", result)
    if sys.byteorder != "little":
        samples.byteswap()
    return samples


def compare(parts, lengths, separate, continuous):
    """Compare raw joins and presentation windows without adjusting the reference."""
    if (not lengths or any(type(n) is not int or n < 1024 for n in lengths)
            or len(separate) != 2*sum(lengths) or not len(separate) <= len(continuous) < len(separate)+2048):
        raise ValueError("incorrect AAC reference coverage")

    def peak(a, b):
        return max(abs(x-y) for x, y in zip(a, b, strict=True))

    def ratio(pcm, reference):
        result = []
        for side in (0, 1):
            power = math.fsum(x*x for x in reference[side::2])
            result.append(math.sqrt(math.fsum(x*x for x in pcm[side::2])/power) if power else None)
        return result

    raw = array("f")
    rows = []
    start = 0
    for number, (samples, length) in enumerate(zip(parts, lengths, strict=True), 1):
        if len(samples) % 2 or not 2*length <= len(samples) <= 2*(length+1):
            raise ValueError(f"unexpected GStreamer presentation length at file {number}: {len(samples)//2}/{length}")
        if not all(map(math.isfinite, samples)):
            raise ValueError("nonfinite GStreamer output")
        offset = len(raw)//2 - start
        raw.extend(samples)
        left, right = 2*start, 2*(start+length)
        reference = continuous[left:left+2048]
        if not all(map(math.isfinite, reference)) or not all(map(math.isfinite, separate[left:right])):
            raise ValueError("nonfinite FFmpeg output")
        rows.append(dict(file=number, raw_frames=len(samples)//2, presented=length, offset=offset,
                         raw_peak=peak(raw[left:left+2048], reference),
                         presented_peak=peak(samples[:2048], reference),
                         decoder_peak=peak(samples[:2*length], separate[left:right]),
                         rms_ratio=ratio(samples[:2*SHORT], reference[:2*SHORT])))
        start += length
    return rows


def playback(folder, segments, lengths, separate, continuous):
    parts = (play(folder / f"{i:05d}.mp4") for i in range(1, len(segments)+1))
    return compare(parts, lengths, separate, continuous)
