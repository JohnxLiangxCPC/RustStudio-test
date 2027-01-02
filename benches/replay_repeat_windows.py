"""Verify the actual Rust mixer summary on both sides of a picture read."""
import re
import sys

from clock_rejections import annotate


def verify(text):
    markers = list(re.finditer(r"^repeat fixture (\d+) (\d+) (\d+)$", text, re.M))
    expected = {(step, written, first)
                for step, written in ((1600, 3200), (1600, 4800), (800, 3200), (800, 4000))
                for first in (4012, 4140)}
    # Relative raw stamps of the four-packet replay. One synthetic prefix
    # packet precedes the prior packet, the return and the rejection.
    sizes = dict(packets=4, min_frames=128, max_frames=3884, rejected_frames=128)
    gap = dict(start=4012, frames=128, prior_frames=128)
    track = dict(gaps=[gap], losses=[dict(start=4012, frames=128)])
    for i, marker in enumerate(markers):
        key = tuple(map(int, marker.groups()))
        if key not in expected:
            raise ValueError("unexpected or duplicate replay")
        expected.remove(key)
        end = markers[i+1].start() if i+1 < len(markers) else len(text)
        report = text[marker.end():end]
        result = annotate(report, "system", sizes, track, None, None, None)
        sample = result.get("repeated_returns")
        pair, = result["gap_packets"]
        row, = result["rows"]
        accepted = dict(accepted=True, late_frames=0, rejection="absent")
        refused = dict(accepted=False, late_frames=None, rejection="matched")
        if (pair != dict(packet=2, prior=accepted, returning=accepted, following=refused)
                or row["packet"] != 3 or row["mix_overlap"] != 0
                or row["neighbors"] != [dict(gap=0, role="following")]):
            raise ValueError(f"incorrect packet admission at {key}")
        positions = re.findall(r"^Continuous coverage after last miss .*system (\d+), microphone uninterrupted$",
                               report, re.M)
        # The 4000-frame playout has already pulled 4320 mixer frames.
        # A terminal read leaves too little coverage to confirm a recovery.
        expected_positions = {3200: ["4140"], 4000: ["4320"], 4800: []}
        if positions != expected_positions[key[1]]:
            raise ValueError(f"incorrect confirmed return at {key}")
        consumed = key[1] > 3200
        unavailable = 128 if consumed else 0
        readable = 128-unavailable
        if (not sample or sample["reported"] != 1 or sample["upper"] != 1
                or sample.get("positions") != dict(equal=0, different=readable, unavailable=unavailable)
                or sample.get("windows") != dict(open=readable, occupied=0, unavailable=unavailable,
                                                 intact=int(not consumed))):
            raise ValueError(f"inconsistent repeat coverage at {key}")
        snapshot = dict(packet=3, frames=128, intact=not consumed,
                        gap=dict(open=readable, occupied=0, passed=unavailable, expired=0, pending=0),
                        returned=dict(equal=0, different=readable, passed=unavailable, expired=0,
                                      holes=0, pending=0))
        if sample.get("snapshots") != dict(rows=[snapshot], omitted=0):
            raise ValueError(f"incorrect mixer cursor at rejection at {key}")
    if expected:
        raise ValueError("incomplete mixer replay")
    return len(markers)


if __name__ == "__main__":
    count = verify(sys.stdin.read())
    print(f"Verified {count} mixer reports from Rust")
