"""Compare actual missing mixer frames to 10 ms tone windows in a private take."""
from collections import Counter
import re

from recording_content import SHORT


def positions(text, name, frames):
    prefix = f"Private missing {name}: "
    lines = [line for line in text.splitlines() if line.startswith(prefix)]
    if not lines:
        return None
    if len(lines) != 1:
        raise ValueError("duplicate mixer range report")
    fields = lines[0][len(prefix):].split()
    if (len(fields) < 4 or fields[:2] != [str(frames), "frames,"]
            or fields[2:4] != [str(len(fields)-4), "runs"] or len(fields) > 4100):
        raise ValueError("incomplete mixer range report")
    runs = []
    for field in fields[4:]:
        if not re.fullmatch(r"[0-9]{1,7}\+[1-9][0-9]{0,6}", field):
            raise ValueError("invalid missing range")
        start, length = map(int, field.split("+"))
        end = start+length
        if end > frames or (runs and start <= runs[-1][1]):
            raise ValueError("unmerged or out-of-range mixer loss")
        runs.append((start, end))
    return runs


def summarize(runs, activity, source, limited, decoded):
    """One bin per source and 480 frames. The middle half is [120,360)."""
    count = len(activity)
    missing = [0]*count
    middle = [0]*count
    touched = [0]*count
    lengths = Counter()
    for start, end in runs:
        lengths[end-start] += 1
        for index in range(start//SHORT, (end-1)//SHORT+1):
            base = index*SHORT
            missing[index] += min(end, base+SHORT)-max(start, base)
            middle[index] += max(0, min(end, base+3*SHORT//4)-max(start, base+SHORT//4))
            touched[index] += 1

    groups = {}
    # Values are windows, missing frames, weak input/limited/AAC speakers,
    # and weak AAC speakers that were also weak before gain.
    for n, center, flag, inp, mix, aac in zip(missing, middle, activity, source, limited, decoded, strict=True):
        if bool(n) != (flag == "G"):
            raise ValueError("missing frames disagree with the input activity")
        band = ("intact" if not n else "full" if n == SHORT else "under_half" if n < SHORT//2
                else "under_three_quarters" if n < 3*SHORT//4 else "at_least_three_quarters")
        if 0 < n < SHORT and center == SHORT//2:
            band += "_center"
        values = groups.setdefault(band, [0]*6)
        values[0] += 1
        values[1] += n
        values[2] += inp.bit_count()
        values[3] += mix.bit_count()
        values[4] += aac.bit_count()
        values[5] += (inp & aac).bit_count()
    return dict(frames=sum(missing), runs=len(runs), longest=max(lengths, default=0),
                common=lengths.most_common(5), multiple=sum(n > 1 for n in touched), bins=groups)
