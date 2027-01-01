"""Reconcile fixed dual-input clock coverage with missing and shared mix frames."""
import re


def input_returns(lines, result):
    pattern = (r"Continuous coverage after last miss in this wait \(48 kHz mix frame\): "
               r"system (\d{1,20}|uninterrupted), microphone (\d{1,20}|uninterrupted)")
    match = re.fullmatch(pattern, lines[0]) if len(lines) == 1 else None
    if not match or "wait_sources" not in result:
        raise ValueError("invalid per-input return report")
    return {name: None if field == "uninterrupted" else int(field)
            for name, field in zip(("system", "microphone"), match.groups(), strict=True)}


def check_input_returns(result, inputs):
    peak, loss = result["longest_wait"], result["wait_sources"]
    start, end = peak["start"], peak["end"]
    values = result["input_returns"]
    for name, value in values.items():
        count = loss[name] + loss["both"]
        if ((value is None) != (count == 0)
                or value is not None and not start+count <= value <= end):
            raise ValueError("impossible per-input return")
        if inputs is not None and name in inputs:
            last = max((min(b, end) for a, b in inputs[name] if a < end and b > start), default=None)
            if value != last:
                raise ValueError("per-input return differs from source intervals")
    final = [name for name, value in values.items() if value == end]
    if not final or not loss["both" if len(final) == 2 else final[0]]:
        raise ValueError("per-input return inconsistent with joint window")


def interruptions(output, frames, either, spans=None, *, inputs=None):
    """Read a continuous probe. Only the last episode can remain unconfirmed."""
    rows = [line for line in output.splitlines() if line.startswith("Mix interruptions")]
    short = [line for line in output.splitlines() if line.startswith("Mix brief returns")]
    locations = [line for line in output.splitlines() if line.startswith("Longest recovered wait")]
    sources = [line for line in output.splitlines() if line.startswith("Recovered wait loss")]
    zeros = [line for line in output.splitlines() if line.startswith("Stable return leading zeros")]
    returns = [line for line in output.splitlines() if line.startswith("Continuous coverage after last miss")]
    if returns and not sources:
        raise ValueError("orphan per-input return")
    if zeros and not sources:
        raise ValueError("orphan stable return zeros")
    if sources and not locations:
        raise ValueError("orphan recovered wait sources")
    if not rows and not short and not locations:  # Clean run or a report saved before these counters existed.
        return None
    if len(rows) != 1:
        raise ValueError("expected one interruption summary")
    match = re.fullmatch(r"Mix interruptions \(10 ms return\): (\d+) confirmed, (\d+) unconfirmed, "
                         r"wait (\d+) frames total, (\d+) frames longest", rows[0])
    if not match:
        raise ValueError("invalid mix interruption report")
    closed, pending, total, longest = map(int, match.groups())
    result = dict(confirmed=closed, unconfirmed=pending, wait_frames=total, longest_frames=longest)
    if short:
        match = re.fullmatch(r"Mix brief returns in confirmed waits: (\d+) frames", short[0])
        if len(short) != 1 or not match:
            raise ValueError("invalid brief return count")
        brief = int(match[1])
        result["brief_frames"] = brief
    if locations:
        pattern = (r"Longest recovered wait in full mix at 48 kHz: start frame (\d+), stable from frame (\d+), "
                   r"(\d+) missing, (\d+) briefly complete")
        match = re.fullmatch(pattern, locations[0]) if len(locations) == 1 else None
        if not match:
            raise ValueError("invalid recovered wait location")
        first, stable, loss, quick = map(int, match.groups())
        result["longest_wait"] = dict(start=first, end=stable, missing=loss, brief=quick)
    if sources:
        pattern = r"Recovered wait loss at 48 kHz: (\d+) system only, (\d+) microphone only, (\d+) both missing"
        match = re.fullmatch(pattern, sources[0]) if len(sources) == 1 else None
        if not match:
            raise ValueError("invalid recovered wait sources")
        result["wait_sources"] = dict(zip(("system", "microphone", "both"), map(int, match.groups()), strict=True))
    if returns:
        result["input_returns"] = input_returns(returns, result)
    if zeros:
        pattern = (r"Stable return leading zeros before gain \(first 480 frames\): "
                   r"system left (\d+), right (\d+), microphone left (\d+), right (\d+)")
        match = re.fullmatch(pattern, zeros[0]) if len(zeros) == 1 else None
        if not match or max(map(int, match.groups())) > 480:
            raise ValueError("invalid stable return zeros")
        sl, sr, ml, mr = map(int, match.groups())
        result["return_zeros"] = [[sl, sr], [ml, mr]]
    validate_interruptions(result, frames, either, spans, inputs=inputs)
    return result


def validate_interruptions(result, frames, either, spans=None, *, inputs=None):
    """Check measured counts and recovery positions after parsing text or saved JSON."""
    closed, pending = result["confirmed"], result["unconfirmed"]
    total, longest = result["wait_frames"], result["longest_frames"]
    # Each confirmation consumes a complete 480-frame window. Shorter
    # returns between two misses may extend the wait beyond the loss count.
    if (pending > 1 or not 0 < closed + pending <= either
            or bool(closed) != bool(longest) or total > closed * longest
            or total < longest + max(0, closed - 1)
            or max(either, total + pending) + 480 * closed > frames
            or not pending and total < either
            or total > either - pending + 479 * (either - pending - closed)):
        raise ValueError("inconsistent mix interruption totals")
    if "brief_frames" in result:
        brief = result["brief_frames"]
        settled = total - brief
        if (settled < closed or either - settled < pending or (not pending and settled != either)
                or brief > 479 * (settled - closed) or either + brief + 480 * closed > frames):
            raise ValueError("inconsistent brief return count")
    if "longest_wait" in result:
        if not closed or "brief_frames" not in result:
            raise ValueError("invalid recovered wait location")
        peak = result["longest_wait"]
        first, stable, loss, quick = peak["start"], peak["end"], peak["missing"], peak["brief"]
        other_loss = total - brief - loss
        if (stable + 480 > frames or stable-first != longest or loss+quick != longest
                or not loss or quick > min(brief, 479*(loss-1))
                or other_loss < closed-1 or brief-quick > 479*(other_loss-(closed-1))
                or (closed == 1 and (other_loss or brief != quick))):
            raise ValueError("inconsistent recovered wait location")
    if "wait_sources" in result:
        if "longest_wait" not in result or sum(result["wait_sources"].values()) != loss:
            raise ValueError("invalid recovered wait sources")
    if "input_returns" in result:
        check_input_returns(result, inputs)
    if spans is not None:
        # Independently group the ordered union of per-input losses.
        waits = []
        peak = None
        observed = missing = 0
        start = None
        for i, (a, b) in enumerate(spans):
            missing += b - a
            if start is None:
                start = a
            end = spans[i + 1][0] if i + 1 < len(spans) else frames
            if end - b >= 480:
                if peak is None or b-start > peak["end"]-peak["start"]:
                    peak = dict(start=start, end=b, missing=missing, brief=b-start-missing)
                waits.append(b - start)
                observed += b - start - missing
                missing = 0
                start = None
        if (closed, pending, total, longest) != (len(waits), int(start is not None),
                                                sum(waits), max(waits, default=0)):
            raise ValueError("mix interruptions disagree with source intervals")
        if "longest_wait" in result and peak != result["longest_wait"]:
            raise ValueError("recovered wait location differs from source intervals")
        if "brief_frames" in result and observed != brief:
            raise ValueError("brief returns disagree with source intervals")


def loss_ranges(output, data):
    """Use corrected frame ranges only, including ranges without packet classification."""
    from audio_gaps import mix_losses

    tracks = {k: dict(missing=data[k]["missing"], missing_runs=data[k]["runs"],
                      longest_gap=data[k]["longest"]) for k in ("system", "microphone")}
    traces = mix_losses(output, tracks, data["shared"], data["expected"], allow_unclassified=True)
    spans, detail = merged_ranges(traces)
    # A joint time-bin comparison requires complete traces on both inputs.
    return (spans, detail) if spans is not None else (None, None)


def merged_ranges(traces):
    if traces is None:
        return None, None
    if not all(track["complete"] for track in traces.values()):
        return None, {name: track for name, track in traces.items() if track["complete"]}
    merged = []
    for start, end in sorted((s["start"], s["start"] + s["frames"])
                             for track in traces.values() for s in track["spans"]):
        if merged and start <= merged[-1][1]:
            merged[-1] = merged[-1][0], max(end, merged[-1][1])
        else:
            merged.append((start, end))
    return merged, traces


def attach_interruptions(output, data, expected, shared, ranges):
    """Share the same recovery checks across live probes and saved device summaries."""
    either = data["system"]["missing"] + data["microphone"]["missing"] - shared
    spans, traces = ranges
    inputs = None if traces is None else {
        name: [(s["start"], s["start"]+s["frames"]) for s in track["spans"]]
        for name, track in traces.items()}
    if returns := interruptions(output, expected, either, spans, inputs=inputs):
        if "longest_wait" in returns:
            returns["verified_ranges"] = spans is not None
        check_sources(returns, data, shared, inputs)
        data["interruptions"] = returns


def check_sources(returns, data, shared, inputs):
    if sources := returns.get("wait_sources"):
        peak = returns["longest_wait"]
        if sources["both"] > shared:
            raise ValueError("recovered wait exceeds shared loss")
        for name in ("system", "microphone"):
            if sources[name] > data[name]["missing"] - shared:
                raise ValueError("recovered wait exceeds input loss")
            if inputs is not None and name in inputs:
                # Clip each disjoint input range independently to the first
                # longest wait. Brief complete returns contribute to neither.
                covered = sum(max(0, min(peak["end"], b)-max(peak["start"], a)) for a, b in inputs[name])
                if covered != sources[name] + sources["both"]:
                    raise ValueError("recovered wait sources differ from source intervals")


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
    ranges = loss_ranges(output, data) if "Longest recovered wait" in output else (None, None)
    attach_interruptions(output, data, expected, shared, ranges)
    data.update(either=either, continuous=either == 0)
    return data
