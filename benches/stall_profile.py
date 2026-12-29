"""Join exact CLI gap edges to profiler counters and shared mixer loss in short trials."""

from collections import Counter
from fractions import Fraction
import re

from worker_trace_pair import ProfileBreak, counters


def shared_frames(text, limit=144000):
    count, = re.findall(r"^Shared mix trace: (\d+) intervals, 0 omitted$", text, re.M)
    frames, = re.findall(r"^Both inputs missing: (\d+) stereo frames$", text, re.M)
    spans = re.findall(r"^Shared mix gap: (\d+) starts (\d+) for (\d+) frames$", text, re.M)
    mixed = set()
    end = -1
    for index, span in enumerate(spans):
        number, first, length = map(int, span)
        if number != index or length == 0 or first <= end or first + length > limit:
            raise ValueError("invalid shared mix range")
        end = first + length
        mixed.update(range(first, end))
    if len(spans) != int(count) or len(mixed) != int(frames):
        raise ValueError("incomplete shared mix trace")
    return mixed


def local_edges(text, name, jumps, ticks, mixed, limit=144000, *, owners=None):
    positions = re.findall(rf"^{name} gap position: (\d+) starts (-?\d+) for (\d+) frames$", text, re.M)
    cycles = re.findall(rf"^{name} gap cycles: (\d+) to (\d+), missing (\d+) input frames$", text, re.M)
    dispatch = re.findall(rf"^{name} gap dispatch: (\d+) (.+)$", text, re.M)
    if not len(positions) == len(cycles) == len(dispatch) == jumps:
        raise ValueError("incomplete input trace")
    if owners is None:
        owners = {}
    elif owners:
        raise ValueError("expected a fresh frame assignment")
    edges = []
    for i, (position, cycle, timing) in enumerate(zip(positions, cycles, dispatch)):
        index, start, frames = map(int, position)
        before, after, length = map(int, cycle)
        if index != i or int(timing[0]) != i or frames != length or length == 0:
            raise ValueError("inconsistent gap index or size")
        wait = None
        if timing[1] != "unavailable":
            match = re.fullmatch(r"elapsed \d+ ns, CPU \d+ ns, runnable wait (\d+) ns, timeslices \d+", timing[1])
            if match is None:
                raise ValueError("invalid scheduler sample")
            wait = int(match[1])
        a, b = ticks.get(before), ticks.get(after)
        delta = None if before >= after or a is None or b is None else b - a
        if delta is not None and delta < 0:
            raise ValueError("xrun counter reset")
        for pos in range(max(start, 0), min(start + frames, limit)):
            if pos in mixed:
                owners[pos] = None if pos in owners else i
        edges.append(dict(start=start, frames=frames, xrun_delta=delta, wait_ns=wait))
    overlap = Counter(owners.values())
    counts = Counter(unmatched=len(mixed)-len(owners), ambiguous=overlap[None])
    for i, edge in enumerate(edges):
        delta = edge["xrun_delta"]
        edge["shared"] = overlap[i]
        counts["unknown" if delta is None else "rise" if delta else "flat"] += overlap[i]
    return edges, dict(counts)


def profile_window(records, lower, upper, pause, matched):
    try:
        return counters(records, lower, upper, matched=matched)
    except ProfileBreak as error:
        if pause is None:
            raise
        # A stopped daemon may produce a discontinuous graph clock. Never
        # subtract counters across it, even if the follower IDs still match.
        begin, end = pause
        left, right = begin - 100_000_000, end + 100_000_000
        if not (lower < left <= error.before <= right < upper and left <= error.after <= right):
            raise
        before = counters(records, lower, left)
        after = counters(records, right, upper)
        matched.update(system={}, microphone={})
        return dict(before=before, after=after, clock_step_ns=error.after-error.before,
                    sequence_step=error.step, status="discontinuous")


def verify_waits(output, diagnostics, row):
    for name, label in (("system", "System audio"), ("microphone", "Microphone")):
        prefix = f"{label} capture worker runnable wait measured at "
        lines = [line for line in diagnostics.splitlines() if line.startswith(prefix)]
        track = row[name]
        hint = f"{label} recorded zero runnable wait at "
        advice = [line for line in diagnostics.splitlines() if line.startswith(hint)]
        relative = f"{label} largest wait relative to packet duration at traced gap "
        peaks = [line for line in diagnostics.splitlines() if line.startswith(relative)]
        if prefix in output or hint in output or relative in output:
            raise ValueError("scheduler hint on stdout")
        if "timing" not in track:
            if lines or advice or peaks:
                raise ValueError("unexpected scheduler hint")
            continue
        edges = track.get("edges")
        if edges is None:
            edges, _ = local_edges(output, name, track["jumps"], {}, set())
            track["wait_ns"] = [edge["wait_ns"] for edge in edges]
        samples = [(i, e["wait_ns"], span[0])
                   for i, (e, span) in enumerate(zip(edges, track["intervals_ns"], strict=True))
                   if e["wait_ns"] is not None]
        expected = f'{prefix}{len(samples)} of {len(edges)} traced gaps ({track["jumps"]} total). '
        if samples:
            index, peak, _ = max(samples, key=lambda item: item[1])
            long = sum(ns * 48000 >= frames * 1_000_000_000 for _, ns, frames in samples)
            expected += (f"Peak {peak} ns at gap {index}. "
                         f"Wait reached one packet period in {long} measured intervals.")
        else:
            expected += "Wait unavailable."
        zero = sum(ns == 0 for _, ns, _ in samples)
        track["zero_waits"] = zero
        check = (f"{hint}{zero} of {len(samples)} measured gaps. Capture can still stall. "
                 "Check PipeWire xrun counters across those gaps.")
        slow = [(i, ns, frames) for i, ns, frames in samples if frames and ns*48000 >= frames*1_000_000_000]
        expected_peaks = []
        if slow:
            i, ns, frames = max(slow, key=lambda item: Fraction(item[1], item[2]))
            expected_peaks.append(f"{relative}{i} ({ns} ns runnable wait, prior packet {frames} frames). "
                                  "Check CPU contention and compare with encoding paused.")
        if peaks != expected_peaks:
            raise ValueError("incorrect wait relative to packet duration")
        if advice != ([check] if zero else []):
            raise ValueError("incorrect zero wait advice")
        if lines != [expected]:
            raise ValueError("incorrect capture scheduling advice")


def compare(output, row, records, lower, upper, pause):
    matched = {}
    row["profile"] = profile_window(records, lower, upper, pause, matched)
    mixed = shared_frames(output)
    row["shared_frames"] = len(mixed)
    for name in ("system", "microphone"):
        track = row[name]
        if len(mixed) > track["expired"] + track["holes"] + track["underrun"]:
            raise ValueError("shared loss exceeds individual loss")
        edges, totals = local_edges(output, name, track["jumps"], matched[name], mixed)
        track.update(edges=edges, shared=totals)
    if row["stall"] == "probe" and not any(
            edge["xrun_delta"] for name in matched for edge in row[name]["edges"]):
        raise ValueError("no probe gap with matched xrun increase")
