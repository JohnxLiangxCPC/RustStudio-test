"""Reconcile a failed take's stable returns with its full pre-gain mix."""
import re

from audio_gaps import interrupted_coverage

BLOCK = 480
NUMBER = r"([0-9]{1,20})"
SEPARATOR = "  ·  "


def interrupted_returns(text):
    """Check only one attempt. A new take cannot confirm an earlier interruption."""
    rows = [s for s in text.splitlines() if s.startswith("Full mix interruptions")]
    measured = interrupted_coverage(text, require_classes=True)
    if measured is None and not rows:
        return None
    if not measured or "coverage" not in measured or len(rows) != 1:
        raise ValueError("expected one interruption summary and exact coverage")
    coverage = measured["coverage"]
    lost = coverage["incomplete_frames"]
    mixed = coverage["mixed_frames"]
    fields = iter(rows[0].split(SEPARATOR))

    def read(pattern):
        match = re.fullmatch(pattern, next(fields, ""))
        if not match:
            raise ValueError("missing or malformed interruption field")
        return tuple(map(int, match.groups()))

    label = next(fields)
    if label != "Full mix interruptions (may include unsaved audio)":
        raise ValueError("unexpected interruption scope")
    started, closed, pending = read(
        rf"{NUMBER} started, {NUMBER} recovered for at least 10 ms, {NUMBER} unconfirmed")
    if not 0 < started == closed + pending <= lost:
        raise ValueError("invalid interruption count")
    recovered, unresolved = lost, 0
    if pending:
        recovered, unresolved = read(
            rf"Missing frames at 48 kHz: {NUMBER} in recovered interruptions, "
            rf"{NUMBER} in unconfirmed interruptions")
    # Both input tails end at the same mix position. The longer tail is a
    # lower bound because earlier short returns can belong to the same event.
    tail = max(measured.get("ending_frames", {}).values(), default=0)
    if (recovered + unresolved != lost or unresolved < max(tail, pending)
            or recovered < closed):
        raise ValueError("missing-frame split contradicts pre-gain coverage")

    total = longest = brief = 0
    if closed:
        total, longest = read(
            rf"Wait to first stable input at 48 kHz: {NUMBER} frames total, {NUMBER} longest")
        if total > recovered:
            brief, = read(rf"{NUMBER} frames of shorter returns included")
        if not 1 <= longest <= total - closed + 1 or total > longest * closed:
            raise ValueError("impossible recovery wait")
    if (next(fields, None) is not None or total != recovered + brief
            or brief > (recovered - closed) * (BLOCK - 1)
            or lost + brief + BLOCK * closed > mixed):
        raise ValueError("recovery window contradicts full mix")
    return dict(mixed=mixed, missing=lost, recovered=recovered, unresolved=unresolved,
                confirmed=closed, pending=pending, brief=brief, longest_wait=longest,
                ending=tail)


def initial_returns(text, first_return):
    summary = interrupted_returns(text)
    if first_return:
        two_interruptions(summary)
    return summary


def two_interruptions(summary):
    """The controlled first take has one restored mic gap and one terminal gap."""
    if (not summary or (summary["confirmed"], summary["pending"]) != (1, 1)
            or summary["unresolved"] != summary["ending"]
            or not 4800 <= summary["recovered"] <= 9600
            or summary["ending"] <= summary["recovered"] or summary["brief"]
            or summary["longest_wait"] != summary["recovered"]):
        raise ValueError("expected one short recovery before terminal loss")


def first_file_return(audio):
    """Require a mic-only dip bracketed by good stereo in the first published MP4."""
    if audio["windows"] < 80:
        raise ValueError("short first recording")
    result = {}
    for mode in ("independent", "continuous"):
        levels = audio[mode]
        # Examine 100..800 ms, away from startup and the terminal cut.
        middle = set(range(10, 80))
        weak = [middle.intersection(levels["microphone"][side]) for side in ("left", "right")]
        common = weak[0] & weak[1]
        if (any(middle.intersection(levels["system"][side]) for side in ("left", "right"))
                or len(common) < 6 or max(common) - min(common) + 1 != len(common)
                or not weak[0].union(weak[1]) <= set(range(20, 70))):
            raise ValueError("expected a stereo microphone dip between two intact intervals")
        result[mode] = dict(start_ms=min(common)*10, duration_ms=len(common)*10)
    return result
