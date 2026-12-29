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
