"""Validate paired calibration markers on the corrected mixer timeline."""
import math
import re

from mix_buckets import RATE, loss_buckets, loss_windows, per_second_rows, trace_rows
from pulse_age import read_mix_ages


MAX_TRACE_SECONDS = 28800


def one(text, prefix, pattern):
    rows = [line[len(prefix):] for line in text.splitlines() if line.startswith(prefix)]
    if len(rows) != 1 or not (match := re.fullmatch(pattern, rows[0])):
        raise ValueError(f"missing, duplicate or malformed {prefix.strip()} row")
    return tuple(map(int, match.groups()))


def pulse_report(text, seconds, mixed):
    """Signed relative positions on the corrected mix timeline, in stereo frames."""
    values = one(
        text, "Input pulses", r": (\d+) pairs at 48000 Hz, system (\d+)\.\.(\d+), "
        r"mic minus system first (-?\d+), last (-?\d+), min (-?\d+), max (-?\d+), change (-?\d+) frames")
    return checked_pulses(seconds, mixed, *values)


def checked_pulses(seconds, mixed, pairs, start, end, first, last, minimum, maximum, change):
    """Validate the same signed measurements in raw logs and saved numeric reports."""
    if (not 3 <= seconds <= MAX_TRACE_SECONDS or pairs < 2 or abs(pairs - mixed // RATE) > 1
            or not -RATE // 4 <= minimum <= min(first, last) <= max(first, last) <= maximum <= RATE // 4
            or change != last - first or len({minimum, maximum} - {first, last}) > pairs - 2):
        raise ValueError("inconsistent pulse comparison")
    for a, b in ((start, end), (start + first, end + last)):
        if (not 240 <= a <= RATE + 960 or not 672 <= mixed - b <= RATE + 960
                or abs(b - a - (pairs - 1) * RATE) > (pairs - 1) * RATE // 10):
            raise ValueError("invalid pulse bounds or cadence")
    return dict(pairs=pairs, system_first=start, system_last=end, first_frames=first,
                last_frames=last, min_frames=minimum, max_frames=maximum, change_frames=change,
                change_ms=change * 1000 / RATE, relative_ppm=change * 1_000_000 / (end - start))


def trace_seconds(result):
    # The shared host interval may end inside a second. Its final callbacks
    # can cross the requested boundary, with one extra bucket reserved.
    seconds = result["requested_seconds"]
    count = (result["mixed_frames"] + RATE - 1) // RATE
    if not 3 <= seconds <= MAX_TRACE_SECONDS or not 1 <= count <= seconds + 1:
        raise ValueError("invalid pulse trace duration")
    return count


def check_marker_coverage(result, pairs, losses):
    """A missing frame resets the detector, even inside the quiet guards."""
    gap = result.get("longest_shared_gap")
    for channel in range(2):
        # Cadence was checked first, so these minimum spans never overlap on
        # the same channel. A span can straddle a bucket or partial host tail.
        required = [0] * len(losses)
        name = ("system", "microphone")[channel]
        spans = result.get(name, {}).get("mix_losses", {}).get("spans", [])
        cursor = 0
        for pair in pairs:
            start, end = pair[channel] - 240, pair[channel] + 432 + 240
            if gap and start < gap["start"] + gap["frames"] and gap["start"] < end:
                raise ValueError("pulse overlaps a shared gap")
            # Match both input-specific guards against all recorded gaps, even
            # if the largest common gap is elsewhere. Both lists are ordered.
            while cursor < len(spans) and spans[cursor]["start"] + spans[cursor]["frames"] <= start:
                cursor += 1
            if cursor < len(spans) and spans[cursor]["start"] < end:
                raise ValueError(f"pulse overlaps a {name} mixer gap")
            for second in range(start // RATE, (end - 1) // RATE + 1):
                required[second] += min(end, (second + 1) * RATE) - max(start, second * RATE)
        for i, (minimum, loss) in enumerate(zip(required, losses)):
            if minimum + loss[channel] > min(RATE, result["mixed_frames"] - i * RATE):
                raise ValueError("insufficient received frames for pulse and guards")


def pulse_trace(text, result):
    """Cross-check relative onsets and complete mix-second buckets against the summary."""
    seconds = trace_seconds(result)
    summary = result.get("pulses")
    if not summary:
        raise ValueError("pulse trace requires a verified comparison")

    pairs = list(trace_rows(text, "Pulse pair", r"system (\d+), microphone (\d+)", summary["pairs"]))
    losses, shared = per_second_rows(text, "Pulse second", seconds)
    deltas = [mic - system for system, mic in pairs]
    if (pairs[0][0] != summary["system_first"] or pairs[-1][0] != summary["system_last"]
            or deltas[0] != summary["first_frames"] or deltas[-1] != summary["last_frames"]
            or min(deltas) != summary["min_frames"] or max(deltas) != summary["max_frames"]):
        raise ValueError("pulse trace disagrees with summary")
    for index in range(2):
        if any(abs(b[index] - a[index] - RATE) > RATE // 10 for a, b in zip(pairs, pairs[1:])):
            raise ValueError("invalid pulse trace cadence")
    check_marker_coverage(result, pairs, losses)
    trace = dict(pairs=[dict(system=a, microphone=b) for a, b in pairs],
                 missing_by_second=loss_buckets(result, losses, shared))
    if ages := read_mix_ages(text, pairs):
        trace["mix_age"] = ages
    return trace


def offset_range(offsets, first, stop):
    """Signed mic minus system counts. Keep the same baseline across all windows."""
    if first == stop:
        return None
    values = offsets[first:stop]
    peak = max(range(first, stop), key=lambda i: abs(offsets[i] - offsets[0]))
    return dict(first=values[0], last=values[-1], minimum=min(values), maximum=max(values),
                peak_pair=peak, peak_change=offsets[peak] - offsets[0])


def offset_trend(pairs, offsets, first, stop):
    """Fit mic minus system against measured system positions on the corrected mix."""
    n = stop-first
    if n < 3:
        # Two points define a line but cannot show a departure from it.
        return None
    x = [pairs[i]["system"]-pairs[first]["system"] for i in range(first, stop)]
    y = offsets[first:stop]
    sx, sy = sum(x), sum(y)
    denominator = n*sum(t*t for t in x)-sx*sx
    if denominator <= 0 or x[-1] <= 0:
        raise ValueError("invalid system pulse span")
    numerator = n*sum(t*v for t, v in zip(x, y))-sx*sy
    # Carry the common denominator through the residuals so ties remain exact
    # even for sub-frame changes late in an eight-hour trace.
    residuals = [(n*v-sy)*denominator-(n*t-sx)*numerator for t, v in zip(x, y)]
    scale = n*denominator
    peak = max(range(n), key=lambda i: abs(residuals[i]))
    return dict(span_frames=x[-1], slope_ppm=1_000_000*numerator/denominator,
                endpoint_ppm=1_000_000*(y[-1]-y[0])/x[-1],
                rms_frames=math.sqrt(sum(r*r for r in residuals)/n)/scale,
                peak_pair=first+peak, peak_residual_frames=residuals[peak]/scale)


def pulse_windows(trace, mixed):
    """Group verified pairs by system onset, and losses by actual mix time."""
    pairs = trace["pairs"]
    offsets = [p["microphone"] - p["system"] for p in pairs]
    rows = []
    cursor = 0
    for window in loss_windows(trace["missing_by_second"], mixed):
        first = cursor
        while cursor < len(pairs) and pairs[cursor]["system"] < window["end"]:
            cursor += 1
        rows.append(dict(window, first_pair=first if cursor > first else None,
                         pairs=cursor - first, offset_frames=offset_range(offsets, first, cursor),
                         offset_trend=offset_trend(pairs, offsets, first, cursor)))
    return rows


def decoded_step(pairs, offsets, shift, first, stop):
    """Attribute the largest decoded step to its right-hand pair, including window cuts."""
    right = max(1, first)
    if right >= stop:
        return None
    peak = max(range(right, stop), key=lambda i: abs(offsets[i]-offsets[i-1]))
    decoded = offsets[peak]-offsets[peak-1]
    codec = shift[peak]-shift[peak-1]
    return dict(steps=stop-right, pair=peak, system_span=pairs[peak]["system"]-pairs[peak-1]["system"],
                corrected_frames=decoded-codec, decoded_frames=decoded, codec_frames=codec)


def decoded_windows(windows, pairs, offsets):
    """Keep the original groups and x coordinates for both sides of the codec."""
    shift = [offset - (p["microphone"] - p["system"]) for offset, p in zip(offsets, pairs, strict=True)]
    rows = []
    for window in windows:
        first = window["first_pair"]
        row = dict(window, decoded_offset_frames=None, codec_shift_frames=None,
                   decoded_offset_trend=None, codec_shift_trend=None, peak_decoded_step=None)
        if first is not None:
            stop = first + window["pairs"]
            row["peak_decoded_step"] = decoded_step(pairs, offsets, shift, first, stop)
            row["decoded_offset_frames"] = offset_range(offsets, first, stop)
            peak = max(range(first, stop), key=lambda i: abs(shift[i]))
            row["codec_shift_frames"] = dict(pair=peak, change=shift[peak])
            row["decoded_offset_trend"] = offset_trend(pairs, offsets, first, stop)
            row["codec_shift_trend"] = offset_trend(pairs, shift, first, stop)
        rows.append(row)
    return rows


def pulse_excursion(summary, trace=None):
    """Largest absolute change in microphone minus system offset from the first pair."""
    first = summary["first_frames"]
    maximum = max(first - summary["min_frames"], summary["max_frames"] - first)
    result = dict(frames=maximum, ms=maximum * 1000 / RATE)
    if trace is not None:
        for i, pair in enumerate(trace["pairs"]):
            delta = pair["microphone"] - pair["system"] - first
            if abs(delta) == maximum:
                result.update(pair=i, change_frames=delta, system_frame=pair["system"])
                break
        else:
            raise ValueError("pulse excursion missing from trace")
    return result
