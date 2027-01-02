"""Locate repeated profiler windows on the private recording's 48 kHz mix clock."""
from collections import Counter

from fixture_cadence import RATE, TRACKS
from lite_mixer_onsets import mix_origin
from pipewire_cycles import ticks


def anchor(text, records, lower, upper, data):
    """Convert each absolute endpoint once, before removing the host clock origin."""
    origin = mix_origin(text, TRACKS, private=False)
    if origin is None:
        return None
    stamps = [r["nsec"] for r in records if r.get("type") == "clock" and lower <= r["nsec"] <= upper]
    if (len(stamps) != data["observations"] or len(stamps) < 2 or stamps[-1]-stamps[0] != data["span_ns"]
            or any(a > b for a, b in zip(stamps, stamps[1:]))):
        raise ValueError("inconsistent observed clock range")
    times = Counter(map(ticks, stamps))
    endpoints = set(stamps)

    def point(t):
        if t not in endpoints or times[ticks(t)] != 1:
            raise ValueError("ambiguous driver boundary")
        return ticks(t)-origin

    spans = []
    for w in data["repeat_details"]:
        if not w["unique"]:
            raise ValueError("non-unique window")
        first = lower+w["offset_ns"]
        a, b = point(first), point(first+w["span_ns"])
        if b-a != w["span"]:
            raise ValueError("window length changed")
        spans.append([a, b])
    return dict(observed=[point(stamps[0]), point(stamps[-1])], windows=spans,
                first_offset_ns=stamps[0]-lower)


def regions(data, mapping):
    """Partition the recording at unique endpoints. Keep unsampled edges separate."""
    start, stop = mapping["observed"]
    base = mapping["first_offset_ns"]
    if (any(type(x) is not int for x in (start, stop, base)) or base < 0 or start >= stop
            or abs((stop-start)*10**9-data["span_ns"]*RATE) >= 10**9 or data["omitted_windows"]):
        raise ValueError("incomplete worker coverage")
    cursor = start
    result = []

    def add(a, b, index):
        first, end = max(0, a), min(60*RATE, b)
        if first < end:
            result.append((first, end, index))

    add(0, start, "unobserved")
    for i, ((a, b), w) in enumerate(zip(mapping["windows"], data["repeat_details"], strict=True)):
        if (type(a) is not int or type(b) is not int or w["unique"] is not True
                or not cursor <= a < b <= stop or b-a != w["span"]
                or abs((a-start)*10**9-(w["offset_ns"]-base)*RATE) >= 10**9
                or abs((b-start)*10**9-(w["offset_ns"]+w["span_ns"]-base)*RATE) >= 10**9):
            raise ValueError("invalid relative window")
        add(cursor, a, "outside")
        add(a, b, i)
        cursor = b
    add(cursor, stop, "outside")
    add(stop, 60*RATE, "unobserved")
    if sum(b-a for a, b, _ in result) != 60*RATE:
        raise ValueError("incomplete clock partition")
    return result
