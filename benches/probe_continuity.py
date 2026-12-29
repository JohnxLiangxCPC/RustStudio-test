"""Reconcile fixed dual-input clock coverage with missing and shared mix frames."""
import re


def interruptions(output, frames, either, spans=None):
    """Read a continuous probe. Only the last episode can remain unconfirmed."""
    rows = [line for line in output.splitlines() if line.startswith("Mix interruptions")]
    short = [line for line in output.splitlines() if line.startswith("Mix brief returns")]
    if not rows and not short:  # Clean run or a report saved before these counters existed.
        return None
    if len(rows) != 1:
        raise ValueError("expected one interruption summary")
    match = re.fullmatch(r"Mix interruptions \(10 ms return\): (\d+) confirmed, (\d+) unconfirmed, "
                         r"wait (\d+) frames total, (\d+) frames longest", rows[0])
    if not match:
        raise ValueError("invalid mix interruption report")
    closed, pending, total, longest = map(int, match.groups())
    # Each confirmation consumes a complete 480-frame window. Shorter
    # returns between two misses may extend the wait beyond the loss count.
    if (pending > 1 or not 0 < closed + pending <= either
            or bool(closed) != bool(longest) or total > closed * longest
            or total < longest + max(0, closed - 1)
            or max(either, total + pending) + 480 * closed > frames
            or not pending and total < either
            or total > either - pending + 479 * (either - pending - closed)):
        raise ValueError("inconsistent mix interruption totals")
    result = dict(confirmed=closed, unconfirmed=pending, wait_frames=total, longest_frames=longest)
    if short:
        match = re.fullmatch(r"Mix brief returns in confirmed waits: (\d+) frames", short[0])
        if len(short) != 1 or not match:
            raise ValueError("invalid brief return count")
        brief = int(match[1])
        settled = total - brief
        if (settled < closed or either - settled < pending or (not pending and settled != either)
                or brief > 479 * (settled - closed) or either + brief + 480 * closed > frames):
            raise ValueError("inconsistent brief return count")
        result["brief_frames"] = brief
    if spans is not None:
        # Independently group the ordered union of per-input losses.
        waits = []
        observed = missing = 0
        start = None
        for i, (a, b) in enumerate(spans):
            missing += b - a
            if start is None:
                start = a
            end = spans[i + 1][0] if i + 1 < len(spans) else frames
            if end - b >= 480:
                waits.append(b - start)
                observed += b - start - missing
                missing = 0
                start = None
        if (closed, pending, total, longest) != (len(waits), int(start is not None),
                                                sum(waits), max(waits, default=0)):
            raise ValueError("mix interruptions disagree with source intervals")
        if short and observed != brief:
            raise ValueError("brief returns disagree with source intervals")
    return result


def summarize(output, seconds):
    def numbers(pattern):
        rows = re.findall("^" + pattern, output, re.M)
        if len(rows) != 1:
            raise ValueError("expected one row for " + pattern.split(":")[0])
        return tuple(map(int, rows[0] if isinstance(rows[0], tuple) else [rows[0]]))

    expected = seconds * 48000
    shared, = numbers(r"Both inputs missing: (\d+) stereo frames$")
    data = dict(expected=expected, shared=shared)
    either = -shared
    for name in ("system", "microphone"):
        covered, missing = numbers(rf"{name}: (\d+)/{expected} aligned frames, missing (\d+),")
        runs, longest = numbers(rf"{name}: .*missing runs (\d+), longest (\d+) frames$")
        loss = numbers(rf"{name} missing frames: expired (\d+), holes (\d+), underrun (\d+)$")
        packets, jumps, widest = numbers(rf"{name} input: (\d+) packets, forward gaps (\d+), widest (\d+) frames,")
        raw, rejected = numbers(rf"{name} packet sizes: (\d+) raw frames, (\d+) rejected frames,")
        accepted, measured, interrupted, pending = numbers(
            rf"{name} clock coverage: (\d+) accepted frames, (\d+) measured, (\d+) interrupted, (\d+) pending$")
        if (sum(loss) != missing or covered + missing != expected or shared > missing
                or longest > missing or bool(missing) != bool(runs) or not covered or not packets
                or accepted != measured + interrupted + pending or accepted + rejected != raw):
            raise ValueError(f"inconsistent {name} counters")
        clock = None
        if measured:
            pattern = (rf"^{name} clock: (\d+) windows, (\d+) input frames over (\d+) ticks, "
                       r"mean ([+-]\d+\.\d+) ppm, min ([+-]\d+\.\d+) ppm, max ([+-]\d+\.\d+) ppm, "
                       r"outside correction limit (\d+)$")
            (windows, frames, ticks, mean, low, high, outside), = re.findall(pattern, output, re.M)
            if int(frames) != measured or not int(ticks) or not 0 <= int(outside) <= int(windows):
                raise ValueError("inconsistent clock windows")
            clock = dict(windows=int(windows), ticks=int(ticks), mean_ppm=float(mean),
                         min_ppm=float(low), max_ppm=float(high), outside=int(outside))
        elif output.splitlines().count(f"{name} clock: unavailable") != 1:
            raise ValueError("unexpected clock estimate")
        data[name] = dict(missing=missing, expired=loss[0], holes=loss[1], underrun=loss[2],
                          runs=runs, longest=longest, packets=packets, jumps=jumps, widest=widest,
                          raw=raw, rejected=rejected, measured=measured, interrupted=interrupted,
                          pending=pending, clock=clock)
        either += missing
    if either > expected:
        raise ValueError("inconsistent intersection")
    if returns := interruptions(output, expected, either):
        data["interruptions"] = returns
    data.update(either=either, continuous=either == 0)
    return data
