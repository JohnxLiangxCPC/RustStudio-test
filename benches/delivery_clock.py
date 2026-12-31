"""Compare raw deliveries from two probes using the same parent monotonic epoch."""
import re

PREFIX = "PipeWire delivery bounds"
INPUTS = ("system", "microphone")


def read(error):
    lines = [s for s in error.splitlines() if s.startswith(PREFIX)]
    if not lines:
        return None
    count = r"([0-9]{1,20})"
    span = rf"{count}\.\.{count} ns"
    pattern = rf"{PREFIX}: width {count} ns, system {span}, microphone {span}"
    match = re.fullmatch(pattern, lines[0]) if len(lines) == 1 else None
    if not match:
        raise ValueError("malformed or duplicate delivery bounds")
    width, a, b, c, d = map(int, match.groups())
    if a > b or c > d or max(b, d)+width >= 2**64:
        raise ValueError("invalid delivery bounds")
    return dict(width_ns=width, system=dict(first_ns=a, last_ns=b), microphone=dict(first_ns=c, last_ns=d))


def gap(original, replacement, stop):
    """Each process has one common uncertainty, shared by both input streams."""
    if original is None and replacement is None:
        return None
    if original is None or replacement is None or stop is None:
        raise ValueError("incomplete delivery clocks")
    left, right = INPUTS
    if (original[left]["last_ns"] + stop[left]["delivery_to_stop_ns"]
            != original[right]["last_ns"] + stop[right]["delivery_to_stop_ns"]):
        raise ValueError("final deliveries disagree with dispatch stop")
    # Fresh capture is started only after the previous process exits.
    # Use the same clock error for both routes, including their later endpoints.
    result = {}
    latest = [original[k]["last_ns"] for k in INPUTS]
    first = [replacement[k]["first_ns"] for k in INPUTS]
    windows = [*zip(INPUTS, latest, first, strict=True),
               ("neither", max(latest), min(first)), ("either", min(latest), max(first))]
    for name, start, end in windows:
        upper = end + replacement["width_ns"] - start
        if upper < 0:
            raise ValueError("replacement predates original delivery")
        result[name] = dict(lower_ns=max(0, end-start-original["width_ns"]), upper_ns=upper)
    return result
