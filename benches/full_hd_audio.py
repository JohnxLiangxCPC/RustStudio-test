"""Compare independently decoded and uninterrupted AAC at actual Full HD mixer losses."""
from array import array
from itertools import accumulate
import math
import subprocess
import sys

from recording_content import LEAD_IN, SHORT, joined_aac, stereo_windows
from recording_xruns import mixer_report


def measure(separate, joined, counts, frames, ranges):
    """Use one lead-in across the whole recording, including cuts inside a loss."""
    if (frames <= 0 or any(type(n) is not int or n <= 0 for n in counts)
            or sum(counts) != (frames + LEAD_IN + 1023)//1024
            or len(separate) != len(joined) or len(joined) != sum(counts)*2048):
        raise ValueError("incorrect Full HD AAC coverage")
    cuts = [n*1024 - LEAD_IN for n in accumulate(counts[:-1])]

    def window(start, end, *, tones=False):
        left, right = 2*(LEAD_IN+start), 2*(LEAD_IN+end)
        overlap = sum(max(0, min(end, cut+1024)-max(start, cut)) for cut in cuts)
        sample = dict(restart_frames=overlap)
        for label, pcm in (("independent", separate), ("continuous", joined)):
            levels = [math.sqrt(math.fsum(x*x for x in pcm[left+i:right:2])/(end-start)) for i in (0, 1)]
            if not all(math.isfinite(x) for x in levels):
                raise ValueError("nonfinite decoded AAC")
            sample[label] = dict(rms=levels)
            if tones:
                sample[label]["tones"] = stereo_windows(pcm, [start])
        sample["max_difference"] = max(abs(separate[i]-joined[i]) for i in range(left, right))
        return sample

    result = []
    previous = 0
    for i, part in enumerate(ranges):
        start, size = part["start"], part["frames"]
        end = start + size
        following = ranges[i+1]["start"] if i+1 < len(ranges) else frames
        inputs = {key: part[key]["gaps"] for key in ("system", "microphone") if key in part}
        if not inputs or not previous <= start < end <= following <= frames:
            raise ValueError("invalid mixer loss partition")
        # Only compare full adjacent windows where neither input was missing.
        result.append(dict(start=start, frames=size, inputs=inputs, missing=window(start, end),
                           before=window(start-SHORT, start, tones=True) if start-previous >= SHORT else None,
                           after=window(end, end+SHORT, tones=True) if following-end >= SHORT else None))
        previous = end
    return result


def decode_losses(folder, segments, separate, text, tracks, frames):
    total, mix = mixer_report(text, tracks)
    if total != frames or not mix or mix["ranges"] is None:
        raise ValueError("need complete mixer coverage for AAC comparison")
    counts = [s["audio_packets"] for s in segments]
    with joined_aac(folder, segments) as source:
        joined = array("f", subprocess.check_output(
            ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-f", "aac", "-i", "pipe:0",
             "-map", "0:a:0", "-f", "f32le", "pipe:1"], stdin=source, timeout=30))
    if sys.byteorder != "little":
        joined.byteswap()
    return measure(separate, joined, counts, frames, mix["ranges"])
