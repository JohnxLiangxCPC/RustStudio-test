"""Relative capture diagnostics used by the synthetic recording test."""
import re


def ticks(ns):
    return (ns * 48000 + 500_000_000) // 1_000_000_000


EMPTY_REASONS = ("zero_size", "empty_zero", "empty_sized")
SKIP_REASONS = ("gap", "header_corrupt", "chunk_corrupt", "empty", *EMPTY_REASONS, "no_clock")
GAP_REASONS = ("header", "skipped_header", *SKIP_REASONS, "pause", "route")


def packet_reasons(text, marked):
    """The producer emits each cause once in a fixed order, even after multiple skips."""
    causes = [] if text == "none" else text.split("+")
    if (bool(causes) != marked or causes != [item for item in GAP_REASONS if item in causes]
            or ("skipped_header" in causes and not set(causes).intersection(SKIP_REASONS))
            or ("empty" in causes and set(causes).intersection(EMPTY_REASONS))):
        raise ValueError("inconsistent native discontinuity reasons")
    return causes


def empty_declaration(text, reasons):
    """Decode a skipped buffer declaration relative to the caller's anchor."""
    if "empty" in reasons or ("empty_sized" in reasons) != (text != "none"):
        raise ValueError("empty span disagrees with following packet")
    if text in ("none", "untraced", "layout", "clock", "disjoint", "corrupt"):
        if text == "corrupt" and "chunk_corrupt" not in reasons:
            raise ValueError("missing corrupt chunk marker")
        return dict(status=text)
    match = re.fullmatch(r"([1-9][0-9]{0,9}) chunks ([1-9][0-9]{0,19}) frames at (0|-?[1-9][0-9]{0,19})", text)
    if not match:
        raise ValueError("malformed empty span")
    chunks, frames, offset = map(int, match.groups())
    if chunks >= 2**32 or not chunks <= frames <= chunks * ((2**32 - 1) // 8):
        raise ValueError("impossible empty span")
    return dict(status="positioned", chunks=chunks, frames=frames, offset=offset)


def empty_span(text, reasons, previous, missing):
    """Intersect a declaration with the raw half-open gap, independently of mixer coverage."""
    span = empty_declaration(text, reasons)
    if span["status"] != "positioned":
        return span
    offset = span["offset"]
    end = offset + span["frames"]
    # At least one possible absolute origin must keep both neighboring
    # packet starts and the entire neutral declaration within u64.
    if max(previous, -offset) + max(missing, end) >= 2**64:
        raise ValueError("impossible empty span")
    overlap = max(0, min(end, missing) - max(offset, 0))
    return dict(span, trailing=missing - end, overlap=overlap, uncovered=missing - overlap)


def unsigned(item, key):
    value = item.get(key)
    if type(value) is not int or value < 0:
        raise ValueError(f"invalid profiler {key}")
    return value


def follower_state(item):
    """A triggered snapshot can still contain the preceding wake time."""
    status = item.get("status")
    if status == "not-triggered":
        return "not_triggered"
    if status not in ("triggered", "finished"):
        return "unknown"
    signal, awake, finish = (unsigned(item, key) for key in ("signal", "awake", "finish"))
    if not signal or not awake:
        return "unknown"
    if awake < signal:
        return "wake_before_signal"
    if finish < awake:
        return "finish_before_wake"
    return "ordered"
