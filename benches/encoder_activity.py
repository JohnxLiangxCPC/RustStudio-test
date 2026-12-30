"""Bracket auxiliary FFmpeg process CPU increments on the recorder's monotonic clock."""
from bisect import bisect_left, bisect_right
import ctypes
import time
from typing import NamedTuple

from pipewire_cycles import first_callback_bounds, ticks
from recording_xruns import gap_history


class Reading(NamedTuple):
    start: int
    end: int
    cpu: int


def process_clock(child):
    """Use the POSIX process clock for this live child, never our own CPU clock."""
    if child.poll() is not None or child.pid <= 0:
        raise ValueError("auxiliary encoder stopped")
    clock = ctypes.c_int()
    get_clock = ctypes.CDLL(None).clock_getcpuclockid
    get_clock.argtypes = (ctypes.c_int, ctypes.POINTER(ctypes.c_int))
    get_clock.restype = ctypes.c_int
    error = get_clock(child.pid, ctypes.byref(clock))
    if error:
        raise OSError(error, "auxiliary process CPU clock unavailable")
    return clock.value


def observe(child, deadline):
    """Sample only from the test controller while waiting for the next checkpoint."""
    clock = process_clock(child)
    readings = []
    while time.monotonic() < deadline:
        start = time.monotonic_ns()
        value = time.clock_gettime_ns(clock)
        readings.append(Reading(start, time.monotonic_ns(), value))
        time.sleep(.0005)
    return readings


def summary(rows):
    if len(rows) < 2 or any(not 0 <= r.start <= r.end or r.cpu < 0 for r in rows):
        raise ValueError("invalid auxiliary CPU observation")
    largest = 0
    for a, b in zip(rows, rows[1:]):
        if a.end > b.start or b.cpu < a.cpu:
            raise ValueError("discontinuous auxiliary CPU observations")
        largest = max(largest, b.start-a.end)
    return dict(samples=len(rows), span_ns=rows[-1].start-rows[0].end,
                cpu_ns=rows[-1].cpu-rows[0].cpu, max_unsampled_ns=largest)


def bounds(rows, start, stop):
    """Return counter increments inside and around both uncertain wait edges."""
    first = bisect_left(rows, start[1], key=lambda r: r.start)
    last = bisect_right(rows, stop[0], key=lambda r: r.end) - 1
    before = bisect_right(rows, start[0], key=lambda r: r.end) - 1
    after = bisect_left(rows, stop[1], key=lambda r: r.start)
    if before < 0 or after >= len(rows):
        return None
    return dict(inner_ns=rows[last].cpu-rows[first].cpu if first < last else None,
                outer_ns=rows[after].cpu-rows[before].cpu,
                extra_ns=start[0]-rows[before].start + rows[after].end-stop[1])


def gap_ranges(pairs):
    """Keep a track's full raw timestamp gaps. Never reorder a reversed clock."""
    spans = []
    for left, right in pairs:
        a, b = int(left), int(right)
        if b <= a or spans and a < spans[-1][1]:
            return None
        spans.append((a, b))
    return spans


def windows(rows, start, wait, shift, phase, gaps):
    """Compare one event wait with equal windows half or two frames away."""
    stop = (start[0]+wait, start[1]+wait)
    result = dict(wait=bounds(rows, start, stop))
    # Do not count another part of the same long wait as a control.
    width = stop[1]-start[0]
    if width <= shift:
        for name, offset in (("earlier", -shift), ("later", shift)):
            result[name] = bounds(rows, (start[0]+offset, start[1]+offset),
                                  (stop[0]+offset, stop[1]+offset))
    if phase is not None and gaps is not None and width <= phase:
        for name, offset in (("prior_phase", -phase), ("next_phase", phase)):
            left = (start[0]+offset, start[1]+offset)
            right = (stop[0]+offset, stop[1]+offset)
            # Reject contact at either rounded boundary as well as overlap.
            first, last = ticks(left[0]), ticks(right[1])
            if not any(a <= last and b >= first for a, b in gaps):
                result[name] = bounds(rows, left, right)
    return result


def compare(rows, cycle, dispatch, shift, *, phase=None, gaps=None):
    """Keep the final poll and an identifiable earlier peer-only poll separate."""
    parts = dispatch["poll_ns"]
    if not dispatch.get("callback_cycle_ns") or not parts or "wait" not in parts or "after" not in parts:
        return None
    low, high = first_callback_bounds(cycle, dispatch)
    wait, after = parts["wait"], parts["after"]
    if high < low or min(wait, after) < 0:
        raise ValueError("invalid event wait")
    start = (low-after-wait, high-after-wait)
    result = windows(rows, start, wait, shift, phase, gaps) if wait else {}

    # Durations are totals by poll class. Only a sole intervening iteration
    # identifies both the wait and the route which received PCM.
    cb = (dispatch.get("earlier") or {}).get("callback")
    if (dispatch.get("intervening") == 1 and cb and cb.get("count") == 1
            and cb.get("routes") == ["peer_pcm"] and cb.get("wait_ns")
            and {"before", "intervening", "between_polls"} <= parts.keys()
            and {"wall_ns", "before_ns", "after_ns"} <= cb.keys()):
        slack, wall = parts["between_polls"], parts["intervening"]
        before, duration, tail = cb["before_ns"], cb["wait_ns"], cb["after_ns"]
        if (min(parts["before"], slack, before, duration, tail) < 0
                or wall != cb["wall_ns"] or wall != before + duration + tail):
            raise ValueError("invalid peer poll timing")
        # All unassigned time could precede or follow the earlier poll.
        distance = parts["before"] + wall - before
        peer = (start[0]-distance-slack, start[1]-distance)
        result["peer"] = windows(rows, peer, duration, shift, phase, gaps)
        result["peer"]["uncertainty_ns"] = peer[1]-peer[0]
    return result or None


def activity(rows, fps, text, tracks):
    result = summary(rows)
    if result["span_ns"] < 55 * 10**9 or not result["cpu_ns"] or fps not in (25, 30):
        raise ValueError("insufficient auxiliary CPU coverage")
    shift = result["shift_ns"] = round(500_000_000 / fps)
    # At 128 frames per packet, two pictures are exactly 30 or 25 packets.
    # Round once, independently of the half-frame controls.
    phase = result["phase_ns"] = round(2_000_000_000 / fps)
    for name in ("system", "microphone"):
        pairs, _ = gap_history(text, name)
        spans = gap_ranges(pairs)
        result[name] = [compare(rows, int(end), gap["dispatch"], shift, phase=phase, gaps=spans)
                        for (_, end), gap in zip(pairs, tracks[name]["gaps"], strict=True)]
    return result
