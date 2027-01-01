"""Verify the actual Rust mixer summary on both sides of a picture read."""
import re
import sys

from clock_rejections import repeat_count


def verify(text):
    markers = list(re.finditer(r"^repeat fixture (\d+) (\d+) (\d+)$", text, re.M))
    expected = {(step, written, first)
                for step, written in ((1600, 3200), (1600, 4800), (800, 3200), (800, 4000))
                for first in (4012, 4140)}
    # Relative raw stamps of the four-packet replay. One synthetic prefix
    # packet precedes the prior packet, the return and the rejection.
    sizes = dict(packets=4, min_frames=128, max_frames=3884, rejected_frames=128)
    gap = dict(start=4012, frames=128, prior_frames=128)
    rows = {3: (dict(start=4140, start_step=0, reasons=[], frames=128), 0)}
    for i, marker in enumerate(markers):
        key = tuple(map(int, marker.groups()))
        if key not in expected:
            raise ValueError("unexpected or duplicate replay")
        expected.remove(key)
        end = markers[i+1].start() if i+1 < len(markers) else len(text)
        sample = repeat_count(text[marker.end():end], "system", sizes, [gap], [2], rows, 0)
        consumed = key[1] > 3200
        unavailable = 128 if consumed else 0
        readable = 128-unavailable
        if (not sample or sample["reported"] != 1 or sample["upper"] != 1
                or sample.get("positions") != dict(equal=0, different=readable, unavailable=unavailable)
                or sample.get("windows") != dict(open=readable, occupied=0, unavailable=unavailable,
                                                 intact=int(not consumed))):
            raise ValueError(f"inconsistent repeat coverage at {key}")
    if expected:
        raise ValueError("incomplete mixer replay")
    return len(markers)


if __name__ == "__main__":
    count = verify(sys.stdin.read())
    print(f"Verified {count} mixer reports from Rust")
