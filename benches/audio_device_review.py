"""Selected offline device checks for the synthetic wait-count fixture."""
import math
from mix_buckets import RATE


def integer(row, key, minimum=0):
    value = row[key]
    if type(value) is not int or value < minimum:
        raise ValueError(f"invalid {key}")
    return value


def runnable_summary(track):
    """Divide by timed raw pairs only. Keep unknown samples visible."""
    waits = track["runnable_waits"]
    packets = integer(waits, "packets", 1)
    result = dict(packets=packets)
    total = 0
    for kind in ("contiguous", "gap", "other"):
        counts = waits[kind]
        reached = integer(counts, "reached")
        measured = integer(counts, "below") + reached
        unknown = integer(counts, "unavailable")
        if kind == "gap" and measured + unknown != integer(track, "timestamp_gaps"):
            raise ValueError("runnable waits disagree with timestamp gaps")
        total += measured + unknown
        result[kind] = dict(measured=measured, reached=reached, unavailable=unknown,
                            reached_percent=100*reached/measured if measured else None)
    if packets >= 2**64 or total != packets-1:
        raise ValueError("runnable waits disagree with input packet count")
    return result


def track_summary(track, mixed):
    missing = integer(track, "missing")
    if missing >= mixed or missing != sum(integer(track, k) for k in ("expired", "holes", "underrun")):
        raise ValueError("inconsistent missing frames")
    result = dict(missing=missing, resyncs=integer(track, "resyncs"), clock=None, coverage=None)
    if "runnable_waits" in track:
        result["runnable_waits"] = runnable_summary(track)
    clock = track["clock"]
    measured = 0
    if clock is not None:
        measured = integer(clock, "input_frames", 1)
        ticks = integer(clock, "elapsed_ticks", 1)
        windows = integer(clock, "windows", 1)
        outside = integer(clock, "outside_limit")
        mean = (measured-ticks)*1_000_000/ticks
        ppm = clock["mean_ppm"]
        if (type(ppm) not in (int, float) or not math.isfinite(ppm) or abs(mean-ppm) > .005001
                or not RATE*windows <= measured < (RATE+9600)*windows or outside > windows):
            raise ValueError("inconsistent clock measurement")
        result["clock"] = dict(mean_ppm=ppm, measured=measured, windows=windows, outside_limit=outside)
    if "coverage" in track:
        coverage = track["coverage"]
        accepted = integer(coverage, "accepted", 1)
        pending = integer(coverage, "pending", 1)
        interrupted = integer(coverage, "interrupted")
        if (integer(coverage, "measured") != measured or pending >= RATE+9600
                or measured+pending+interrupted != accepted):
            raise ValueError("inconsistent clock coverage")
        result["coverage"] = dict(accepted=accepted, interrupted=interrupted, pending=pending,
                                  measured_percent=100*measured/accepted)
    return result
