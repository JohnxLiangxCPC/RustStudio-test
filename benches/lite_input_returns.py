"""Verify the copied return positions independently from the fixture's pre-gain coverage."""
from itertools import chain

from lite_missing_runs import positions
from recording_content import SHORT

NAMES = ("system", "microphone")
LOCATION = "Lite Longest recovered wait in full mix at 48 kHz: "
COVERAGE = "Lite Continuous coverage after last miss in this wait (48 kHz mix frame): "


def longest(runs, frames):
    """Join overlapping losses and bridge only complete intervals shorter than 10 ms."""
    union = []
    for start, end in sorted(chain.from_iterable(runs)):
        if union and start <= union[-1][1]:
            union[-1] = (union[-1][0], max(union[-1][1], end))
        else:
            union.append((start, end))
    best = None
    first = None
    missing = 0
    for i, (start, end) in enumerate(union):
        if first is None:
            first = start
        missing += end-start
        until = frames if i+1 == len(union) else union[i+1][0]
        if until-end >= SHORT:
            if best is None or end-first > best[1]-best[0]:
                best = first, end, missing
            first = None
            missing = 0
    if best is None:
        return None
    start, end, missing = best
    returned = [max((b for a, b in losses if start <= a < end), default=None) for losses in runs]
    return dict(start=start, end=end, missing=missing, brief=end-start-missing, inputs=returned)


def verify(text, submitted):
    """The private fixture exports only complete submitted blocks, never mixer lookahead."""
    frames = submitted//SHORT*SHORT
    runs = [positions(text, name, frames) for name in NAMES]
    if None in runs or not frames:
        raise ValueError("missing per-input mix coverage")
    expected = longest(runs, frames)
    lines = [s for s in text.splitlines() if s.startswith(("Lite Longest recovered wait",
                                                           "Lite Continuous coverage after last miss"))]
    if expected is None:
        if lines:
            raise ValueError("stable return unconfirmed within submitted blocks")
        return None
    a, b = ["uninterrupted" if n is None else str(n) for n in expected["inputs"]]
    if lines != [LOCATION + "start frame {start}, stable from frame {end}, {missing} missing, "
                 "{brief} briefly complete".format(**expected), COVERAGE + f"system {a}, microphone {b}"]:
        raise ValueError("copied returns disagree with per-input coverage")
    return expected
