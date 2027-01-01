"""Measure the two private fixture tones at actual accepted silent packet positions."""
from itertools import accumulate
import math

from numbered_returns import PACKET, RATE
from recording_content import LEAD_IN


def dot(a, b):
    return math.fsum(x*y for x, y in zip(a, b, strict=True))


def levels(samples):
    """Joint least squares. Short windows do not separate 440 and 660 Hz bins."""
    n = len(samples)
    if n < PACKET or not all(math.isfinite(s) for s in samples):
        raise ValueError("invalid tone window")
    # Modified Gram-Schmidt with a constant term and both unknown phases.
    basis, triangular = [], []
    columns = [[1.0]*n]
    for hz in (440, 660):
        for trig in (math.cos, math.sin):
            columns.append([trig(math.tau*hz*i/RATE) for i in range(n)])
    for column in columns:
        factors = []
        for unit in basis:
            factor = dot(unit, column)
            factors.append(factor)
            column = [x-factor*y for x, y in zip(column, unit, strict=True)]
        norm = math.sqrt(dot(column, column))
        if not norm > 1e-8:
            raise ValueError("ambiguous tone basis")
        basis.append([x/norm for x in column])
        triangular.append([*factors, norm])
    coeff = [dot(unit, samples) for unit in basis]
    for i in reversed(range(len(coeff))):
        coeff[i] /= triangular[i][i]
        for j in range(i):
            coeff[j] -= coeff[i]*triangular[i][j]
    return dict(microphone=math.hypot(*coeff[1:3]), system=math.hypot(*coeff[3:5]),
                rms=math.sqrt(dot(samples, samples)/n))


def measure(data, tracks, files, frames, pcm=None):
    """Apply the one-time lead to separately decoded, unedited stereo segments."""
    counts = [f["audio_packets"] for f in files]
    if (not counts or any(type(n) is not int or n <= 0 for n in counts)
            or any("presented" in f for f in files)
            or sum(counts) != (frames+LEAD_IN+1023)//1024
            or pcm is not None and len(pcm) != sum(counts)*2048):
        raise ValueError("unexpected numbered AAC layout")
    cuts = [n*1024-LEAD_IN for n in accumulate(counts[:-1])]

    def window(start, size):
        end = start+size
        if start < 0 or end > frames:
            return None
        restart = sum(max(0, min(end, cut+1024)-max(start, cut)) for cut in cuts)
        missing = {}
        for name in ("system", "microphone"):
            missing[name] = sum(max(0, min(end, s["start"]+s["frames"])-max(start, s["start"]))
                                for s in tracks[name]["losses"])
        sample = dict(start=start, frames=size, restart_frames=restart, missing=missing)
        if pcm is not None:
            left, right = 2*(start+LEAD_IN), 2*(end+LEAD_IN)
            sample["channels"] = [levels(pcm[left+i:right:2]) for i in (0, 1)]
        return sample

    result = []
    for run in data["zero_reads"]["runs"]:
        if run["mask"] != 3:
            continue
        start, size = run["start"], run["count"]*PACKET
        result.append(dict(packet=run["packet"], before=window(start-size, size),
                           during=window(start, size), after=window(start+size, size)))
    return result


def verify(take):
    data = take["numbered_returns"]
    tracks = take["cycles" if take["stage"] == "complete" else "packets"]
    expected = measure(data, tracks, take["files"], 60*RATE)
    for ref, row in zip(expected, data["aac_silence"], strict=True):
        if type(row["packet"]) is not int or row["packet"] != ref["packet"]:
            raise ValueError("wrong AAC delivery")
        for k in ("before", "during", "after"):
            sample = row[k]
            if ref[k] is None and sample is None:
                continue
            if not isinstance(sample, dict) or ref[k] is None:
                raise ValueError("invalid AAC window bounds")
            if (any(type(sample[key]) is not int for key in ("start", "frames", "restart_frames"))
                    or any(type(v) is not int for v in sample["missing"].values())
                    or any(sample[key] != v for key, v in ref[k].items())):
                raise ValueError("wrong AAC window")
            channels = sample["channels"]
            if len(channels) != 2 or any(set(c) != {"system", "microphone", "rms"}
                                         or any(type(v) not in (int, float) or not math.isfinite(v) or v < 0
                                                for v in c.values()) for c in channels):
                raise ValueError("invalid AAC levels")
    return data["aac_silence"]
