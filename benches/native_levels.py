"""Compare decoded stereo RMS at the exact shared mixer loss positions."""
import math

from recording_content import LEAD_IN


def regions(shared, frames):
    if any(type(i) is not int or not 0 <= i < frames for i in shared):
        raise ValueError("shared sample outside presentation")
    starts = sorted(i for i in shared if i-1 not in shared)
    ends = sorted(i+1 for i in shared if i+1 not in shared)
    for i, (start, end) in enumerate(zip(starts, ends, strict=True)):
        # Never extend either flank through the next common loss or into AAC padding.
        lo = max(ends[i-1] if i else 0, start-128)
        hi = min(starts[i+1] if i+1 < len(starts) else frames, end+128)
        yield lo, start, end, hi


def measure(shared, frames, continuous, restart):
    expected = ((frames + LEAD_IN + 1023) // 1024) * 2048
    if len(continuous) != expected or len(restart) != expected:
        raise ValueError("invalid AAC sample count")

    def rms(pcm, left, right):
        if left == right:
            return None
        result = []
        for side in range(2):
            start = 2*(LEAD_IN + left) + side
            stop = 2*(LEAD_IN + right) + side
            value = math.sqrt(math.fsum(x*x for x in pcm[start:stop:2]) / (right-left))
            if not math.isfinite(value):
                raise ValueError("nonfinite decoded gap")
            result.append(round(value, 8))
        return result

    result = []
    for bounds in regions(shared, frames):
        item = dict(bounds=list(bounds))
        for mode, pcm in (("continuous", continuous), ("restart", restart)):
            item[mode] = [rms(pcm, left, right) for left, right in zip(bounds, bounds[1:])]
        result.append(item)
    return result


def validate(items, shared, frames):
    if type(items) is not list:
        raise ValueError("missing decoded levels")
    for item, bounds in zip(items, regions(shared, frames), strict=True):
        if (type(item) is not dict or set(item) != {"bounds", "continuous", "restart"}
                or item["bounds"] != list(bounds) or any(type(i) is not int for i in item["bounds"])):
            raise ValueError("incorrect decoded gap interval")
        for mode in ("continuous", "restart"):
            if type(item[mode]) is not list or len(item[mode]) != 3:
                raise ValueError("incomplete decoded levels")
            for pair, a, b in zip(item[mode], bounds[:-1], bounds[1:], strict=True):
                if a == b and pair is None:
                    continue
                if (a == b or type(pair) is not list or len(pair) != 2
                        or any(type(v) not in (int, float) or not 0 <= v < math.inf for v in pair)):
                    raise ValueError("invalid decoded RMS")
