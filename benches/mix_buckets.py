"""Shared loss checks on the 48 kHz mixer clock, independent of the capture backend."""
import re


RATE = 48000
WINDOW_SECONDS = 300


def shared_mix_ranges(system, mic, start, stop):
    """Intersect two ordered mixer traces in [start, stop), preserving status boundaries."""
    i = j = 0
    while i < len(system) and j < len(mic):
        a, b = system[i], mic[j]
        left = max(a["start"], b["start"], start)
        if left >= stop:
            break
        end_a, end_b = a["start"] + a["frames"], b["start"] + b["frames"]
        right = min(end_a, end_b, stop)
        if left < right:
            yield left, right
        if end_a <= end_b:
            i += 1
        if end_b <= end_a:
            j += 1


def trace_rows(text, prefix, pattern, count):
    lines = [line for line in text.splitlines() if line.startswith(prefix)]
    if len(lines) != count:
        raise ValueError("incomplete pulse trace")
    row = re.compile(rf"{prefix} ([0-9]+): {pattern}")
    for i, line in enumerate(lines):
        match = row.fullmatch(line)
        if not match or match[1] != str(i):
            raise ValueError("malformed pulse trace")
        yield tuple(map(int, match.groups()[1:]))


def per_second_rows(text, prefix, seconds, *, markers=False):
    """An older report has no measured intersections. Never infer them from the smaller total."""
    pattern = r"system missing (\d+), microphone missing (\d+)"
    if markers:
        pattern = r"system missing (\d+), markers (\d+), microphone missing (\d+), markers (\d+)"
    shared = any(line.startswith(prefix) and ", both missing " in line for line in text.splitlines())
    if shared:
        pattern += r", both missing (\d+)"
    rows = list(trace_rows(text, prefix, pattern, seconds))
    if not shared:
        return rows, None
    return [row[:-1] for row in rows], [row[-1] for row in rows]


def check_intersection(left, right, both, size):
    if not max(0, left + right - size) <= both <= min(left, right):
        raise ValueError("impossible simultaneous loss in pulse second")


def second_counts(ranges, seconds):
    # A single continuous loss can straddle several second boundaries.
    counts = [0] * seconds
    for start, end in ranges:
        for second in range(start // RATE, (end - 1) // RATE + 1):
            counts[second] += min(end, (second + 1) * RATE) - max(start, second * RATE)
    return counts


def loss_buckets(result, losses, shared=None):
    sizes = [RATE] * (len(losses) - 1) + [result["mixed_frames"] - RATE * (len(losses) - 1)]
    for index, name in enumerate(("system", "microphone")):
        if (any(row[index] > size for row, size in zip(losses, sizes))
                or sum(row[index] for row in losses) != result[name]["missing"]):
            raise ValueError("pulse trace disagrees with mix totals")
        trace = result[name].get("mix_losses")
        if trace and trace["complete"]:
            ranges = ((span["start"], span["start"] + span["frames"]) for span in trace["spans"])
            actual = second_counts(ranges, len(losses))
            if any(n != row[index] for n, row in zip(actual, losses, strict=True)):
                raise ValueError(f"{name} pulse buckets disagree with mixer loss positions")
    if not (sum(max(0, a + b - size) for (a, b), size in zip(losses, sizes)) <= result["both_missing"]
            <= sum(min(a, b) for a, b in losses)):
        raise ValueError("pulse trace disagrees with shared loss")
    buckets = [dict(system=a, microphone=b) for a, b in losses]
    if shared is not None:
        if sum(shared) != result["both_missing"]:
            raise ValueError("pulse trace disagrees with simultaneous loss total")
        gap = result.get("longest_shared_gap")
        for i, (bucket, count, size) in enumerate(zip(buckets, shared, sizes, strict=True)):
            check_intersection(bucket["system"], bucket["microphone"], count, size)
            if gap:
                overlap = min(i * RATE + size, gap["start"] + gap["frames"]) - max(i * RATE, gap["start"])
                if overlap > count:
                    raise ValueError("longest shared gap exceeds pulse second")
            bucket["both"] = count
        tracks = [result[name].get("mix_losses") for name in ("system", "microphone")]
        if all(track and track["complete"] for track in tracks):
            ranges = shared_mix_ranges(tracks[0]["spans"], tracks[1]["spans"], 0, result["mixed_frames"])
            if second_counts(ranges, len(losses)) != shared:
                raise ValueError("simultaneous pulse buckets disagree with mixer loss positions")
    return buckets


def loss_windows(seconds, mixed):
    """Keep a partial last window and count simultaneous drops once in the union."""
    for second in range(0, len(seconds), WINDOW_SECONDS):
        end = min(mixed, (second + WINDOW_SECONDS) * RATE)
        buckets = seconds[second:second + WINDOW_SECONDS]
        missing = {name: sum(row[name] for row in buckets) for name in ("system", "microphone")}
        window = dict(start=second * RATE, end=end, missing=missing)
        if "both" in buckets[0]:
            missing["both"] = sum(row["both"] for row in buckets)
            window["any_missing"] = missing["system"] + missing["microphone"] - missing["both"]
            # Earliest tie, in mix seconds. Do not invent a peak in a clean window.
            peak = max(range(len(buckets)), key=lambda i: buckets[i]["both"])
            frames = buckets[peak]["both"]
            window["peak_shared_second"] = dict(second=second + peak, frames=frames) if frames else None
        yield window
