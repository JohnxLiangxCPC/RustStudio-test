"""Relate weak decoded tones to the corresponding mixer reads and packet clocks."""
from collections import Counter

from lite_input_marker import read_trace
from recording_content import SHORT


def _weak(channels, count):
    masks = [0]*count
    for side, bit in (("left", 1), ("right", 2)):
        previous = -1
        for index in channels[side]:
            if type(index) is not int or not previous < index < count:
                raise ValueError("invalid steady weak window")
            masks[index] |= bit
            previous = index
    return masks


def _gap_windows(rows, count):
    """Classify each touched bin once, retaining the original rise indicator."""
    labels = {}
    rises = set()
    for row in rows:
        label = row["scope"]
        if label == "matched":
            label = "rise" if row["xruns"] else "flat"
        elif label != "ambiguous":
            label = "unmatched"
        start = max(0, row["start"])
        end = min(count*SHORT, row["start"]+row["frames"])
        if start < end:
            for i in range(start//SHORT, (end-1)//SHORT+1):
                labels[i] = "multiple" if i in labels else label
                if label == "rise":
                    rises.add(i)
    return labels, rises


def tone_path(text, returns, audio, frames):
    """One bit per speaker, one time bin per source. Exclude any partial final bin."""
    count = frames//SHORT
    if not 0 < count <= 6000 or audio["windows"] != count:
        raise ValueError("wrong number of steady tone windows")
    masks, activity = read_trace(text, frames)
    result = {}
    for route, name in enumerate(("system", "microphone")):
        separate = _weak(audio["independent"][name], count)
        joined = _weak(audio["continuous"][name], count)
        labels, rises = _gap_windows(returns[name]["rows"], count)
        outside = "unresolved" if returns[name].get("omitted") else "outside"
        by_gap = {}
        totals = Counter(partial_input=0, rise_window=0, aac_partial_input=0, aac_partial_rise=0)
        for i in range(count):
            source, limited = ((int(x, 16) >> (2*route)) & 3 for x in masks[2*i:2*i+2])
            gap = activity[2*i+route] == "G"
            if gap:
                totals["partial_input"] += 1
            if i in rises:
                totals["rise_window"] += 1
            for stage, value in (("input", source), ("limited", limited),
                                 ("mp4", separate[i]), ("aac", joined[i])):
                totals[stage] += value.bit_count()
            # A speaker can recover and become weak again. Group by the first
            # measured weak stage, even if the intermediate stage recovered.
            totals["aac_input"] += (joined[i] & source).bit_count()
            totals["aac_mix"] += (joined[i] & limited & ~source).bit_count()
            totals["aac_decode"] += (joined[i] & ~(source | limited)).bit_count()
            totals["mp4_only"] += (separate[i] & ~joined[i]).bit_count()
            if joined[i]:
                label = labels.get(i, outside)
                group = by_gap.setdefault(label, Counter())
                group["windows"] += 1
                group["channels"] += joined[i].bit_count()
                group["partial"] += joined[i].bit_count() if gap else 0
                group["input"] += (joined[i] & source).bit_count()
                group["mix"] += (joined[i] & limited & ~source).bit_count()
                group["decode"] += (joined[i] & ~(source | limited)).bit_count()
            if gap:
                totals["aac_partial_input"] += joined[i].bit_count()
                if i in rises:
                    totals["aac_partial_rise"] += joined[i].bit_count()
        for key, total in (("channels", "aac"), ("partial", "aac_partial_input"),
                           ("input", "aac_input"), ("mix", "aac_mix"), ("decode", "aac_decode")):
            if sum(group[key] for group in by_gap.values()) != totals[total]:
                raise ValueError("inconsistent weak window classification")
        result[name] = dict(totals, aac_by_gap={k: dict(v) for k, v in by_gap.items()})
    return result
