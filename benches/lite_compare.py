"""Replay two Lite saves on an isolated graph and check the copied per-minute counts."""
from fractions import Fraction
import json
import os
from pathlib import Path
import re
import time

from lite_pause_retry import first_partial
from worker_trace_pair import NODES


def rate(count, elapsed, scale=1000):
    amount = Fraction(count*scale, elapsed)
    if 0 < amount < Fraction(1, 100):
        return "<0.01"
    rounded = int(amount*100+Fraction(1, 2))
    return f"{rounded//100}.{rounded%100:02d}"


def single_worker_rates(text, takes):
    """Verify the two standalone reports before reading the combined comparison."""
    for scope, key in (("saved", "worker"), ("recording", "recording_worker")):
        lines = re.findall(rf"^Lite {scope} slices (.*)$", text, re.M)
        for line, take in zip(lines, takes, strict=True):
            timing = take.get(key)
            if timing is None:
                if line != "unavailable":
                    raise ValueError("unexpected standalone worker rates")
                continue
            raw, _, display = line.partition(" ")
            if not re.fullmatch(r"[0-9]{1,20}", raw) or int(raw) >= 1 << 64:
                raise ValueError("invalid worker slice count")
            span = timing["elapsed_ns"]
            cpu = rate(timing["runtime_ns"], span)
            wait = timing["wait_ns"]
            waited = f"{rate(wait, span)} ms/s" if wait else "unavailable"
            slices = rate(int(raw), span, 1_000_000_000)
            expected = f"CPU {cpu} ms/s  ·  Runnable wait {waited}  ·  {slices} scheduling slices/s"
            if display != expected:
                raise ValueError("standalone worker rates disagree with capture counters")
            timing.update(slices=int(raw), standalone=display)


def worker_rates(raw, scope="incl. preview"):
    """Use the elapsed time of this counter interval, independently of decoded video."""
    if raw == "unavailable":
        return None
    match = re.fullmatch(r"(\d+) (\d+) (\d+)", raw)
    if not match:
        raise ValueError("invalid worker scheduling fields")
    elapsed, runtime, wait = map(int, match.groups())
    if elapsed <= 0 or max(runtime, wait) >= 1 << 64:
        raise ValueError("invalid worker counters")

    ms = (elapsed+500_000)//1_000_000
    waited = (f"{rate(wait, elapsed)} ms/s" if wait else
              "unavailable (0 ns recorded, kernel wait accounting may be off)")
    line = (f"Audio worker {scope}  ·  {ms//1000}.{ms%1000:03d} s  ·  CPU {rate(runtime, elapsed)} ms/s"
            f"  ·  Runnable wait {waited}")
    return dict(elapsed_ns=elapsed, runtime_ns=runtime, wait_ns=wait, line=line)


def worker_readings(text, scope):
    """Bind each comparison line to the matching take's original slice counter."""
    label = "after preview" if scope == "recording" else "incl. preview"
    rows = [worker_rates(s, label) for s in re.findall(rf"^Lite {scope} scheduling (.*)$", text, re.M)]
    counts = re.findall(rf"^Lite {scope} slices (.*)$", text, re.M)
    if counts:
        for row, line in zip(rows, counts, strict=True):
            if row is None and line == "unavailable":
                continue
            raw, _, _ = line.partition(" ")
            if row is None or not re.fullmatch(r"[0-9]{1,20}", raw) or int(raw) >= 1 << 64:
                raise ValueError("inconsistent scheduling slice counters")
            row["slices"] = int(raw)
            shown = rate(int(raw), row["elapsed_ns"], 10**9)
            row["line"] += f"  ·  {shown} scheduling slices/s"
    return rows


def first_comparisons(text, packets, counts, lines):
    """Check route, take order and one packet of stereo frames per first comparison."""
    rows = [s for s in text.splitlines() if s.startswith("Lite first repeat")]
    if not rows:
        return None
    if len(rows) != 4 or len(packets) != 4 or counts is None:
        raise ValueError("incomplete first repeat comparisons")
    result = []
    names = ["System audio", "Microphone"]*2
    for row, name, count, bounds in zip(rows, names, counts, packets, strict=True):
        prefix = f"Lite first repeat {name} "
        if not row.startswith(prefix):
            raise ValueError("first repeat comparison out of order")
        if not count:
            if row != prefix+"none":
                raise ValueError("first comparison without a measured repeat")
            result.append(None)
            continue
        values = re.fullmatch(r"(\d{1,20}) (\d{1,20}) (\d{1,20})", row[len(prefix):])
        if not values:
            raise ValueError("invalid first comparison")
        frames = list(map(int, values.groups()))
        low, high = map(int, bounds)
        if not max(97, low) <= sum(frames) <= min(9600, high):
            raise ValueError("first comparison outside saved packet sizes")
        result.append(dict(zip(("equal", "different", "unavailable"), frames, strict=True)))

    def describe(index):
        item = result[index]
        if item is None:
            return "no repeat" if counts[index] == 0 else "unavailable"
        return (f"{item['equal']} identical, {item['different']} different, "
                f"{item['unavailable']} unavailable stereo frames")

    for i, name in enumerate(names[:2]):
        if any(result[i::2]):
            expected = (f"{name} first rejected repeat vs buffered audio  ·  Previous {describe(i)}"
                        f"  ·  Latest {describe(i+2)}")
            if lines.count(expected) != 1:
                raise ValueError("first repeat comparison disagrees with saved reports")
            lines.remove(expected)
    return result


def first_intervals(text, counts, lines):
    """Compare each interval with its own saved take, excluding any intervening failure."""
    from clock_rejections import check_first_timing
    rows = [s for s in text.splitlines() if s.startswith("Lite saved interval")]
    marker = " return to first rejected repeat  ·  "
    shown = [s for s in lines if marker in s]
    if not rows and not shown:
        return None
    if len(rows) != 4 or counts is None:
        raise ValueError("incomplete saved repeat timings")
    expected = []
    result = []
    for i, (name, row, count) in enumerate(zip(["System audio", "Microphone"]*2, rows, counts, strict=True)):
        prefix = f"Lite saved interval {name} "
        if not count and row == prefix+"none":
            result.append(None)
            continue
        match = re.fullmatch(prefix+r"dequeue (\d{1,20}) ns, mixer delivery (\d{1,20}) ns, "
                             r"graph clock (?:(-?\d{1,20}) frames|unavailable), "
                             r"stream ticks (?:(\d{1,20}) frames|unavailable)", row)
        if not count or not match:
            raise ValueError("wrong first interval for saved input")
        keys = ("dequeue_ns", "delivery_ns", "graph_step", "stream_step")
        timing = dict(zip(keys, (None if s is None else int(s) for s in match.groups()), strict=True))
        check_first_timing(timing)
        result.append(timing)
        label = "Previous" if i < 2 else "Latest"
        expected.append(name+marker+label+"  ·  "+row[len(prefix):])
    if sorted(shown) != sorted(expected):
        raise ValueError("first repeat timings disagree with saved takes")
    lines[:] = [s for s in lines if marker not in s]
    return result


def first_dispatches(text, intervals, lines):
    """Match signed queue deltas with the corresponding successful recording."""
    rows = [s for s in text.splitlines() if s.startswith("Lite saved first dispatch")]
    marker = " first repeat dispatch  ·  "
    shown = [s for s in lines if marker in s]
    if not rows and not shown:
        return None
    if len(rows) != 4 or intervals is None:
        raise ValueError("incomplete saved repeat dispatches")
    expected, result = [], []
    for i, (name, row, timing) in enumerate(zip(["System audio", "Microphone"]*2, rows, intervals, strict=True)):
        prefix = f"Lite saved first dispatch {name} "
        if row == prefix+"none":
            result.append(None)
            continue
        match = re.fullmatch(prefix+r"(true|false) (-?\d{1,20})", row)
        if (not match or not timing or timing["graph_step"] is None
                or abs(int(match[2])) > 2*(2**64-1)):
            raise ValueError("invalid saved repeat dispatch")
        result.append(dict(same_dispatch=match[1] == "true", queue_change=int(match[2])))
        label = "Previous" if i < 2 else "Latest"
        expected.append(f"{name}{marker}{label}  ·  same dispatch {match[1]}, queue change {match[2]} frames")
    if sorted(shown) != sorted(expected):
        raise ValueError("repeat dispatches disagree with saved recordings")
    lines[:] = [s for s in lines if marker not in s]
    return result


def repeat_counts(text, lines):
    """Check the extra comparison rows against both snapshots in capture order."""
    raw = re.findall(r"^Lite saved repeats(.*)$", text, re.M)
    if not raw:
        return None
    if len(raw) != 4:
        raise ValueError("incomplete saved repeat counters")
    counts = []
    for fields in raw:
        if fields == " unavailable":
            counts.append(None)
            continue
        match = re.fullmatch(r" (\d{1,20}) (\d{1,20}) (\d{1,20})", fields)
        if not match:
            raise ValueError("invalid saved repeat fields")
        packets, gaps, count = map(int, match.groups())
        if not (count <= gaps and count*3 <= packets and gaps+count < packets < 2**64):
            raise ValueError("inconsistent repeat and packet counts")
        counts.append(count)

    for i, name in enumerate(("System audio", "Microphone")):
        pair = counts[i::2]
        if any(pair):
            a, b = ("unavailable" if n is None else str(n) for n in pair)
            expected = (f"{name} rejected repeated starts after one-packet gaps  ·  Previous {a}"
                        f"  ·  Latest {b}  ·  Raw counts, separate from missing frames.")
            if lines.count(expected) != 1:
                raise ValueError("repeat comparison disagrees with saved inputs")
            lines.remove(expected)
    return counts


def check(text, folders, inspect, *, expected_cpus=None, second_request=960, pin_first=False, hold_second=False, hold_first=False, require_first_gap=True):
    counts = [int(v) for v in re.findall(r"^Lite saved (\d+) frames$", text, re.M)]
    inputs = re.findall(r"^Lite saved holes (\d+) (\d+) (\d+)$", text, re.M)
    packets = re.findall(r"^Lite saved packets (\d+) (\d+)$", text, re.M)
    if (second_request == 960 and not hold_second and not hold_first
            and "Lite slice request 1" not in text):
        text = packet_report(text, packets, counts, inputs)
    lines = re.findall(r"^Lite comparison (.*)$", text, re.M)
    # Earlier clipboard reports have only the union and per-input changes.
    shared_line = lines.pop(3) if len(lines) > 3 and lines[3].startswith("Both inputs together ") else None
    repeats = repeat_counts(text, lines)
    comparisons = first_comparisons(text, packets, repeats, lines)
    intervals = first_intervals(text, repeats, lines)
    dispatches = first_dispatches(text, intervals, lines)
    # The two standalone reports are captured in save order. A temporary
    # length on one input must never migrate to its peer or to the next take.
    reports = text.split("Lite length report end\n")
    if len(reports) != 1 and (len(reports) != 3 or "Lite length report " in reports[-1]):
        raise ValueError("incomplete packet length reports")
    sequences = [re.findall(r"^Lite length report (Raw packet lengths  ·  .*)$", part, re.M)
                 for part in reports[:-1]] or [[], []]
    if hold_second and hold_first:
        raise ValueError("expected a change of period setting")
    if hold_second or hold_first:
        order = "Previous on  ·  Latest off" if hold_first else "Previous off  ·  Latest on"
        tag = "Keep audio period steady  ·  " + order
        if lines.count(tag) != 1:
            raise ValueError("missing or incorrect period comparison")
        lines.remove(tag)
    cpus = list(map(int, re.findall(r"^Lite saved worker CPUs (\d+)$", text, re.M)))
    opened = list(map(int, re.findall(r"^Lite opened worker CPUs (\d+)$", text, re.M)))
    single = re.findall(r"^Lite rates (.*)$", text, re.M)
    if (single or expected_cpus is not None) and len(single) != 2:
        raise ValueError("incomplete single-take rate reports")
    if expected_cpus is not None:
        if opened != [expected_cpus]*2 or cpus != [1 if pin_first else expected_cpus, expected_cpus]:
            raise ValueError("worker CPU count differs from the native mask")
    if any(values and (len(values) != 2 or min(values) < 1) for values in (opened, cpus)):
        raise ValueError("incomplete CPU comparison")
    timings = worker_readings(text, "saved")
    if timings and len(timings) != 2:
        raise ValueError("incomplete worker scheduling comparison")
    if not timings:
        timings = [None, None]
    recorded = worker_readings(text, "recording")
    if recorded and len(recorded) != 2:
        raise ValueError("incomplete recording worker scheduling comparison")
    if not recorded:
        recorded = [None, None]
    extra = sum(map(len, sequences))
    rows = len(cpus) + len(opened) + sum(t is not None for t in timings + recorded) + extra
    if len(counts) != 2 or len(inputs) != 2 or not 14+rows <= len(lines) <= 16+rows or len(packets) != 4:
        raise ValueError("incomplete saved comparison")
    if "Buffer gaps per minute" not in lines[0] or "Shared frames" not in lines[-1]:
        raise ValueError("missing gap comparison context")
    outputs = []
    combined = []
    by_input = []
    shared_rates = []
    for index, label in enumerate(("Previous", "Latest")):
        decoded = inspect(folders[index], 30, counts[index])
        frames = decoded["pictures"] * 1600
        offset = 3 + (5 + bool(cpus) + bool(opened) + (timings[0] is not None)
                      + (recorded[0] is not None)) * index
        if index:
            offset += len(sequences[0])
        request = second_request if index else 960
        if lines[offset] != f"{label}  ·  720p30  ·  {frames/48000:.3f} s  ·  {request} frames requested":
            raise ValueError("wrong saved duration, mode or latency request")
        holes = list(map(int, inputs[index]))
        if opened:
            offset += 1
            if lines[offset] != f"Audio worker at open  ·  Allowed logical CPUs {opened[index]}":
                raise ValueError("wrong initial worker CPU count")
        if cpus:
            offset += 1
            message = f"Audio worker at stop  ·  Allowed logical CPUs {cpus[index]}"
            if cpus[index] == 1 and any(holes):
                message += ". If your launcher restricts CPUs, compare a take with normal desktop settings."
            if lines[offset] != message:
                raise ValueError("wrong worker CPU count or advice")
        for timing in (timings[index], recorded[index]):
            if timing is not None:
                offset += 1
                expected = timing["line"]
                # Accept the previous annotated zero format only for a raw zero counter.
                if not timing["wait_ns"] and lines[offset] == expected.replace(
                        "unavailable (0 ns recorded, ", "0.00 ms/s ("):
                    timing["line"] = lines[offset]
                elif lines[offset] != expected:
                    raise ValueError("wrong worker scheduling rate or coverage")
        sizes = []
        for lo, hi in packets[index*2:index*2+2]:
            if not 0 < int(lo) <= int(hi):
                raise ValueError("invalid raw packet sizes")
            sizes.append(lo if lo == hi else f"{lo}–{hi}")
        if lines[offset+1] != f"Raw packet sizes (frames)  ·  System {sizes[0]}  ·  Mic {sizes[1]}":
            raise ValueError("comparison disagrees with raw packet sizes")
        expected_lengths = sequences[index]
        if lines[offset+2:offset+2+len(expected_lengths)] != expected_lengths:
            raise ValueError("packet return differs from saved report")
        offset += len(expected_lengths)
        if min(holes[:2]) < holes[2] or sum(holes[:2])-holes[2] > frames:
            raise ValueError("impossible saved buffer overlap")
        def per_minute(n):
            rate = n*60000/frames
            return "<0.01" if 0 < rate < 0.01 else f"{rate:.2f}"

        combined.append(Fraction((sum(holes[:2])-holes[2])*60000, frames))
        by_input.append([Fraction(n*60000, frames) for n in holes[:2]])
        shared_rates.append(Fraction(holes[2]*60000, frames))
        if single:
            system, mic, shared = holes
            expected = (f"Saved buffer gaps  ·  720p30  ·  {frames/48000:.3f} s  ·  ms/min"
                        f"  ·  System {per_minute(system)}  ·  Mic {per_minute(mic)}  ·  Both {per_minute(shared)}"
                        f"  ·  Either input (overlap counted once) {per_minute(system+mic-shared)}")
            if single[index] != expected:
                raise ValueError("incorrect single-take saved rates")
        for i, name in enumerate(("System audio", "Microphone", "Both at once")):
            n = holes[i]
            unit = "frame" if n == 1 else "frames"
            amount = per_minute(n)
            if lines[offset+2+i] != f"{name}  ·  {n} {unit}  ·  {amount} ms/min":
                raise ValueError("comparison disagrees with saved holes or decoded duration")
        outputs.append(dict(holes=holes, packets=sizes, decoded=decoded))
        if repeats is not None:
            outputs[-1]["rejected_repeats"] = repeats[2*index:2*index+2]
        if comparisons is not None:
            outputs[-1]["first_repeats"] = comparisons[2*index:2*index+2]
        if intervals is not None:
            outputs[-1]["first_intervals"] = intervals[2*index:2*index+2]
        if dispatches is not None:
            outputs[-1]["first_dispatches"] = dispatches[2*index:2*index+2]
        if any(timings):
            outputs[-1]["worker"] = timings[index]
        if any(recorded):
            outputs[-1]["recording_worker"] = recorded[index]
        if single:
            outputs[-1]["rates"] = single[index]
        if opened:
            outputs[-1]["worker_cpus_at_open"] = opened[index]
        if cpus:
            outputs[-1]["worker_cpus_at_stop"] = cpus[index]
    if hold_second or hold_first:
        outputs[0]["steady_requested"] = hold_first
        outputs[1]["steady_requested"] = hold_second
    notes = []
    if second_request != 960:
        for i, name in enumerate(("System audio", "Microphone")):
            a, b = packets[i], packets[i+2]
            if a == b and a[0] == a[1] and any(take["holes"][i] for take in outputs):
                notes.append(f"{name} used {a[0]}-frame packets in both takes despite the change in requested latency.")
    else:
        for i, name in enumerate(("System audio", "Microphone")):
            if not any(take["holes"][i] for take in outputs):
                continue
            old_min, old_max = map(int, packets[i])
            new_min, new_max = map(int, packets[i+2])
            if old_max < new_min or new_max < old_min:
                direction = "longer" if old_max < new_min else "shorter"
                notes.append(f"{name} packets were {direction} in the latest take with the same 960-frame request. "
                             "Check which playback apps were active.")
        outputs[1]["shift_notes"] = notes
    if lines[13+rows:-1] != notes:
        raise ValueError("comparison disagrees with measured packet lengths")
    if second_request != 960:
        outputs[1].update(request=second_request, fixed_notes=notes)
    previous, latest = combined

    def display(amount):
        return "<0.01" if 0 < amount < Fraction(1, 100) else f"{float(amount):.2f}"

    def delta(old, new):
        if old == new:
            return "unchanged"
        direction = "up" if new > old else "down"
        return f"{direction} {display(abs(new-old))} ms/min"

    system, mic = (delta(a, b) for a, b in zip(*by_input, strict=True))
    changes = f"System {system}  ·  Mic {mic}"
    if lines[2] != changes:
        raise ValueError("comparison disagrees with per-input gap changes")
    outputs[1]["input_changes"] = changes
    if shared_line is not None:
        old, new = shared_rates
        expected = (f"Both inputs together  ·  {display(old)} → {display(new)} ms/min"
                    f"  ·  {delta(old, new)}")
        if not any(shared_rates) or shared_line != expected:
            raise ValueError("wrong simultaneous gap change")
        outputs[1]["shared_change"] = shared_line
    change = delta(previous, latest)
    expected = (f"Either input (overlap counted once)  ·  {display(previous)} → "
                f"{display(latest)} ms/min  ·  {change}")
    if lines[1] != expected:
        raise ValueError("comparison disagrees with the union of saved buffer gaps")
    outputs[1]["change"] = expected
    if require_first_gap and not any(outputs[0]["holes"]):
        raise ValueError("first take did not exercise the buffer gap comparison")
    return outputs


def verify_return(text, initial, middle, takes, *, hold_first=False):
    """Reconstruct both raw totals in save order. Only the unlocked take can change."""
    parts = text.split("Lite length report end\n")
    if len(parts) != 3 or "Lite length report " in parts[2]:
        raise ValueError("missing or duplicate length reports")
    for index, (part, take) in enumerate(zip(parts[:2], takes, strict=True)):
        totals = re.findall(r"^Lite raw totals (\d+) (\d+) (\d+)$", part, re.M)
        notes = re.findall(r"^Lite length report (.*)$", part, re.M)
        changed = index == int(hold_first) and initial != middle
        expected = f"{min(initial, middle)}–{max(initial, middle)}" if changed else str(initial)
        if len(notes) != 2*int(changed) or take["packets"] != [expected, expected]:
            raise ValueError("unexpected packet range or length report count")
        take["lengths"] = []
        for i, (name, raw) in enumerate(zip(("System audio", "Microphone"), totals, strict=True)):
            packets, frames, changes = map(int, raw)
            count = 0
            if changed:
                match = re.fullmatch(rf"Raw packet lengths  ·  {name}  ·  {initial} → {middle} → {initial} frames"
                                     rf"  ·  (\d+) (packets?) at {middle} frames before mixing", notes[i])
                if not match:
                    raise ValueError("wrong packet return sequence")
                count = int(match[1])
                if not 0 < count <= packets-2 or match[2] != ("packet" if count == 1 else "packets"):
                    raise ValueError("impossible packet return duration")
            if (packets <= 0 or changes != 2*int(changed)
                    or frames != initial*(packets-count) + middle*count):
                raise ValueError("packet return does not reconstruct the capture")
            take["lengths"].append(dict(packets=packets, raw_frames=frames, middle_packets=count))


def check_latency_tip(text, takes, request):
    """Verify the fixed-packet advice from both decoded saves, by input."""
    tips = re.findall(r"^Lite latency tip (.*)$", text, re.M)
    previous, current = takes
    affected = []
    for i in (0, 1):
        size = previous["packets"][i]
        affected.append(size if size.isdecimal() and 0 < int(size) < 960 and current["packets"][i] == size
                        and previous["holes"][i] and current["holes"][i] else None)
    a, b = affected
    expected = "none"
    if a or b:
        detail = (f"both inputs stayed at {a} frames" if a == b else
                  f"system audio stayed at {a} frames and the mic at {b}" if a and b else
                  f"system audio stayed at {a} frames" if a else f"the mic stayed at {b} frames")
        expected = (f"Input latency request rose from 960 to {request} frames, but {detail} per packet. "
                    "Both saves had gaps. Try a larger playback buffer before previewing again.")
    if tips != [expected]:
        raise ValueError("latency advice disagrees with persistent input gaps")
    return expected != "none"


def check_slice_tip(text, takes):
    """The slice-only trial uses matching settings and verifies allowed CPU counts separately."""
    tips = re.findall(r"^Lite slice tip (.*)$", text, re.M)
    sizes = [value for take in takes for value in take["packets"]]
    fixed = len(set(sizes)) == 1 and sizes[0].isdigit() and int(sizes[0]) > 0
    def increase(index):
        rates = []
        for take in takes:
            system, mic, shared = take["holes"]
            count = (system, mic, system+mic-shared)[index]
            rates.append(Fraction(count*60000, take["decoded"]["pictures"]*1600))
        old, new = ("<0.01" if 0 < rate < Fraction(1, 100) else f"{float(rate):.2f}" for rate in rates)
        if rates[1] > rates[0] and old != new:
            return f"gaps rose from {old} to {new} ms/min"

    expected = "none"
    if fixed:
        system, mic, union = map(increase, range(3))
        if union:
            expected = (f"Saved buffer {union} with the short time slice on. "
                        "Try turning it off for another take under similar load.")
        elif system or mic:
            detail = "Gap rates rose on both inputs" if system and mic else (
                "System audio "+system if system else "Mic "+mic)
            expected = (detail+" with the short time slice on. "
                        "Compare both inputs before keeping this setting.")
    if tips != [expected]:
        raise ValueError("slice advice disagrees with saved gap rates")
    return expected != "none"


def slice_report(text):
    """Reconstruct the post-preview rate change from the two raw counter ranges."""
    label = "Lite comparison Audio CPU time slice  ·  Previous inherited  ·  Latest 500 µs"
    if (re.findall(r"^Lite slice request (.*)$", text, re.M) != ["0", "1"]
            or re.findall(r"^Lite comparison Audio CPU time slice.*$", text, re.M) != [label]):
        raise ValueError("incorrect audio slice comparison")
    return scheduling_change(text.replace(label+"\n", ""))


def packet_report(text, packets, counts=(), inputs=()):
    """Check a common, fixed packet duration on both inputs before comparing rates."""
    if len(packets) != 4:
        raise ValueError("incomplete packet ranges")
    before, after = packets[0][0], packets[2][0]
    if packets != [(before, before)]*2+[(after, after)]*2 or not min(int(before), int(after)):
        return text
    if before == after:
        if len(counts) != 2 or len(inputs) != 2 or min(counts) <= 0:
            return text
        # At fixed duration the two input rates and overlap determine the
        # union, including cases where the losses move between inputs.
        rates = [tuple(Fraction(int(count), frames) for count in fields)
                 for fields, frames in zip(inputs, counts, strict=True)]
        return scheduling_change(text) if rates[0] != rates[1] else text

    def label(size):
        return f"{size} frames ({int(size)/48:.2f} ms)"

    line = f"Lite comparison Packet duration on both inputs  ·  {label(before)} → {label(after)}"
    if re.findall(r"^Lite comparison Packet duration.*$", text, re.M) != [line]:
        raise ValueError("wrong measured packet duration")
    return scheduling_change(text.replace(line+"\n", ""))


def scheduling_change(text):
    readings = worker_readings(text, "recording")
    if readings and len(readings) != 2:
        raise ValueError("incomplete post-preview scheduling counters")
    expected = []
    if readings and all(readings) and all(t["elapsed_ns"] < 1 << 64 for t in readings):
        def change(key):
            if key == "wait_ns" and not all(t[key] for t in readings):
                return "unavailable"
            scale, unit = (10**9, "slices/s") if key == "slices" else (1000, "ms/s")
            old, new = (Fraction(t[key]*scale, t["elapsed_ns"]) for t in readings)
            if old == new:
                return "unchanged"
            direction = "up" if new > old else "down"
            amount = abs(new-old)
            shown = "<0.01" if amount < Fraction(1, 100) else f"{float(amount):.2f}"
            return f"{direction} {shown} {unit}"

        expected.append(f"Lite comparison After preview  ·  Audio thread CPU {change('runtime_ns')}"
                        f"  ·  Runnable wait {change('wait_ns')}")
        if "slices" in readings[0]:
            expected[0] += f"  ·  Scheduling {change('slices')}"
    if re.findall(r"^Lite comparison After preview.*$", text, re.M) != expected:
        raise ValueError("wrong post-preview scheduling change")
    if expected:
        text = text.replace(expected[0]+"\n", "")
    return text


def read_slice(task, proc, portal, cli, *, nice=0):
    from capture_slice import read_slice as parse
    from pipewire_retry_recording import verify_recorder

    verify_recorder(task, proc, portal, cli)
    tid = int(task.parent.name)
    if any(os.sched_getscheduler(pid) != os.SCHED_OTHER or os.getpriority(os.PRIO_PROCESS, pid) != nice
           for pid in (tid, int(task.parents[2].name))):
        raise ValueError("unexpected audio scheduling policy")
    return dict(worker_ns=parse(task.with_name("sched").read_text()),
                leader_ns=parse((task.parents[2]/"sched").read_text()))


def check_slices(slices, *, retried):
    """Read scheduling state from the two live workers, independent of UI selections."""
    from capture_slice import SHORT_NS
    first, second = slices
    if not first["worker_ns"] == first["leader_ns"] == second["leader_ns"] > SHORT_NS:
        raise ValueError("need a stable inherited time slice longer than the experimental request")
    expected = second["leader_ns"] if retried else SHORT_NS
    if second["worker_ns"] != expected:
        raise ValueError("unexpected time slice on the second audio worker")


def fixed_short_suggestions(text, takes, held, second_request):
    """The controlled pause keeps both links active at one negotiated packet size."""
    tips = re.findall(r"^Lite fixed short suggestion ([0-3])$", text, re.M)
    for take, tip, steady, request in zip(takes, tips, held, (960, second_request), strict=True):
        expected = sum(1 << i for i, (loss, size) in enumerate(zip(take["holes"][:2], take["packets"], strict=True))
                       if steady and loss and size.isdecimal() and 0 < int(size) < request)
        if int(tip) != expected:
            raise ValueError("fixed short packet suggestion disagrees with saved holes")
        take["fixed_short_tip"] = expected


def intervening_result(text, folder, preserved, inspect):
    """Only a confirmed segment from the failed take can be decoded."""
    from pipewire_retry_recording import snapshot

    lines = [s for s in text.splitlines() if s.startswith("Lite intervening failure")]
    repeats = [s for s in text.splitlines() if s.startswith("Lite intervening repeats")]
    if folder is None and not lines and not repeats:
        return None
    if folder is None or len(lines) != 1:
        raise ValueError("unexpected failure count in a two-take comparison")
    match = re.fullmatch(r"Lite intervening failure ([1-9]\d*) 1", lines[0])
    if not match or snapshot(folder) != preserved:
        raise ValueError("interrupted recording changed or has invalid counters")
    if len(repeats) != 1:
        raise ValueError("missing or duplicate interrupted repeat counts")
    counts = re.fullmatch(r"Lite intervening repeats (\d{1,20}) (\d{1,20})", repeats[0])
    if not counts or max(map(int, counts.groups())) >= 2**64:
        raise ValueError("invalid interrupted repeat counts")
    result = inspect(folder, 30, int(match[1]), interrupted=True)
    if result["segments"] != 1:
        raise ValueError("intervening failure publication mismatch")
    return dict(result, rejected_repeats=list(map(int, counts.groups())))


def exercise(row, folder, proc, log, connect, wait, dump, inspect, portal, cli, *,
             set_period=None, trace=None, link=None):
    from pipewire_retry_recording import capture_task, pause_recorder

    held = (row.get("hold_first", False), row.get("hold_second", False))
    if any(held):
        from full_hd_lock import verify_locks

    def switch(index, graph):
        if trace is None:
            change(index)
            return
        with trace(graph, capture_task(json.loads(dump()), graph)) as mark:
            change(index, mark)

    def change(index, mark=None):
        def request(frames):
            if mark:
                mark()
            set_period(frames)
            if mark:
                mark()

        request(row["middle_period"])
        time.sleep(.25)
        if row.get("temporary_playback") and any(held):
            owners = verify_locks(json.loads(dump()), held[index])
            if owners != row["owners"][index]:
                raise ValueError("lock owners changed during playback")
            if held[index]:
                row["active_owners"] = owners
        request(row["lite_compare"])

    try:
        if row.get("retry_slice"):
            # Do not try to link the short-lived streams from the failed preview.
            marker = b"Lite restarted preview with inherited scheduling."
            wait(lambda: marker in os.pread(log.fileno(), 1 << 20, 0))
        graph = connect()
        if any(held):
            row["owners"] = [verify_locks(json.loads(dump()), held[0])]
        first = first_partial(folder, wait)
        time.sleep(.28)
        task = capture_task(json.loads(dump()), graph)
        cpus = len(os.sched_getaffinity(int(task.parent.name)))
        retried = row.get("retry_slice", False)
        if row.get("short_second") or retried:
            nice = 5 if retried else 0
            row["slices"] = [read_slice(task, proc, portal, cli, nice=nice)]
        if row.get("pin_first"):
            from pipewire_retry_recording import pressure_placement, verify_recorder

            verify_recorder(task, proc, portal, cli)
            if cpus < 2:
                raise ValueError("need two allowed CPUs to change the first take")
            cpu = min(os.sched_getaffinity(0))
            pressure_placement(task, ((cpu, cpu), None, None), apply=True)
        if "middle_period" in row:
            switch(0, graph)
            time.sleep(.12)
        if not row.get("uninterrupted") and not row.get("pause_short"):
            row["pause"] = pause_recorder(task, proc, portal, cli, 95)
        interrupted = preserved = None
        if row.get("retry_between"):
            from linux_cut_relink import check_detached
            from pipewire_retry_recording import capture_links, snapshot
            from probe_relink import ROUTES

            second_graph = connect(graph[NODES[1]][1], intervening=True)
            interrupted = first_partial(folder, wait)
            if interrupted == first:
                raise ValueError("interrupted recording reused the first folder")
            time.sleep(.59)
            initial = capture_links(json.loads(dump()), second_graph)
            source = row["retry_between"]
            link(*ROUTES[source], "-d")
            check_detached(json.loads(dump()), second_graph, initial, (source,))
            second_graph = connect(second_graph[NODES[1]][1])
            preserved = snapshot(interrupted)
            if row.get("cancel_retry"):
                second_graph = connect(second_graph[NODES[1]][1])
        else:
            second_graph = connect(graph[NODES[1]][1])
        if row.get("short_second") or retried:
            if any(second_graph[k][1] == graph[k][1] for k in NODES):
                raise ValueError("capture nodes did not reopen")
            if first_partial(folder, wait) == first:
                raise ValueError("repeat did not open a new output")
            second_task = capture_task(json.loads(dump()), second_graph)
            row["slices"].append(read_slice(second_task, proc, portal, cli, nice=nice))
            check_slices(row["slices"], retried=retried)
            if row.get("pause_short"):
                time.sleep(.28)
                task = capture_task(json.loads(dump()), second_graph)
                row["second_pause"] = pause_recorder(task, proc, portal, cli, 95)
        if row.get("pause_latency"):
            if first_partial(folder, wait) == first:
                raise ValueError("latency comparison reused the first folder")
            time.sleep(.28)
            task = capture_task(json.loads(dump()), second_graph)
            row["second_pause"] = pause_recorder(task, proc, portal, cli, 95)
        if any(held):
            if any(second_graph[k][1] == graph[k][1] for k in NODES):
                raise ValueError("first capture node survived reselection")
            row["owners"].append(verify_locks(json.loads(dump()), held[1]))
            if row.get("temporary_playback"):
                if first_partial(folder, wait) == first:
                    raise ValueError("player trial reused the first folder")
                time.sleep(.28)
                switch(1, second_graph)
            if row.get("pause_held"):
                if first_partial(folder, wait) == first:
                    raise ValueError("second take reused the first folder")
                time.sleep(.28)
                task = capture_task(json.loads(dump()), second_graph)
                row["second_pause"] = pause_recorder(task, proc, portal, cli, 95)
        if proc.wait(timeout=15):
            raise ValueError("repeat failed")
        if any(held):
            row["owners"].append(verify_locks(json.loads(dump()), False))
    except Exception:
        log.seek(0)
        panic = re.search(r"panicked at ([a-zA-Z0-9/_.:-]+)", log.read())
        if panic:
            raise ValueError(f"repeat failed at {panic[1]}") from None
        raise
    second, = set(folder.iterdir())-{first, interrupted}
    log.seek(0)
    text = log.read()
    restarted = text.splitlines().count("Lite restarted preview with inherited scheduling.")
    if restarted != int(row.get("retry_slice", False)):
        raise ValueError("unexpected number of scheduling retries")
    cancelled = text.splitlines().count("Lite retry preview cancelled before recording")
    if cancelled != int(row.get("cancel_retry", False)):
        raise ValueError("unexpected number of cancelled previews")
    failure = intervening_result(text, interrupted, preserved, inspect)
    if failure is not None:
        row["interrupted"] = failure
    if row.get("short_second"):
        text = slice_report(text)
    if any(held):
        row["requests"] = re.findall(r"^Lite period request (\d+)$", text, re.M)
        if row["requests"] != [str(int(setting)) for setting in held]:
            raise ValueError("saved period requests disagree with the two selections")
    row["takes"] = check(text, [first, second], inspect, expected_cpus=cpus,
                         require_first_gap=not (row.get("uninterrupted") or row.get("pause_short")),
                         second_request=row.get("second_request", 960), pin_first=row.get("pin_first", False),
                         hold_first=held[0], hold_second=held[1])
    single_worker_rates(text, row["takes"])
    if row.get("short_second"):
        row["slice_tip"] = check_slice_tip(text, row["takes"])
    if row.get("second_request", 960) != 960 and not any(held):
        row["latency_tip"] = check_latency_tip(text, row["takes"], row["second_request"])
    if any(held):
        advice = re.findall(r"^Lite playback advice (\d+) (\d+)$", text, re.M)
        if len(advice) != 2:
            raise ValueError("missing playback advice counters")
        for index, take in enumerate(row["takes"]):
            # Both capture links stay up during the stimulus.
            request = row["second_request"] if index else 960
            expected = sum(loss > 0 and int(size.split("–")[-1]) < request
                           for loss, size in zip(take["holes"][:2], take["packets"], strict=True))
            take["advice"] = list(map(int, advice[index]))
            if take["advice"] != ([0, expected] if held[index] else [expected, 0]):
                raise ValueError("playback advice disagrees with the saved period request")
        if row.get("pause_held") and not row["takes"][1]["advice"][1]:
            raise ValueError("did not exercise steady period advice")
        if row.get("pause_held"):
            fixed_short_suggestions(text, row["takes"], held, row.get("second_request", 960))
    if "middle_period" in row:
        verify_return(text, row["lite_compare"], row["middle_period"], row["takes"], hold_first=held[0])
        if row.get("temporary_playback") and any(held):
            # In this fixture only the unlocked take changes, always to a shorter
            # period. Neither capture stream is paused or replaced.
            tips = re.findall(r"^Lite steady suggestion ([0-3])$", text, re.M)
            for take, tip in zip(row["takes"], tips, strict=True):
                affected = sum(1 << i for i, size in enumerate(take["lengths"])
                               if size["middle_packets"] and take["holes"][i])
                if int(tip) != affected:
                    raise ValueError("period suggestion does not match this saved input")
                take["period_tip"] = affected


def run(lite, portal, period, *, second_request=960, pin_first=False, repeat_period=None, middle_period=None,
        hold_second=False, pause_held=False, short_second=False, uninterrupted=False, retry_between=False,
        cancel_retry=False, pause_short=False, retry_slice=False, pause_latency=False):
    from pipewire_retry_recording import trial

    if period not in (128, 256, 512):
        raise ValueError("expected the private 128, 256 or 512 frame driver")
    if second_request not in (960, 1024, 2048):
        raise ValueError("unsupported PipeWire request")
    row = dict(lite_compare=period, second_request=second_request)
    if retry_slice:
        if (short_second or hold_second or pin_first or retry_between or second_request != 960
                or repeat_period is not None or middle_period is not None):
            raise ValueError("slice retry requires unchanged settings after fallback")
        row["retry_slice"] = True
    if pause_latency:
        if (second_request == 960 or pin_first or hold_second or uninterrupted or short_second
                or retry_between or repeat_period is not None or middle_period is not None):
            raise ValueError("second latency pause requires only an increased input latency request")
        row["pause_latency"] = True
    if pause_short:
        if not short_second or uninterrupted:
            raise ValueError("second pause requires an interrupted short slice comparison")
        row["pause_short"] = True
    if retry_between is True:
        retry_between = "microphone"
    if retry_between is not False:
        if retry_between not in ("microphone", "system"):
            raise ValueError("unknown interrupted input")
        if not uninterrupted or {period, repeat_period} != {128, 512} or short_second or hold_second:
            raise ValueError("retry comparison requires distinct periods on the two successful saves")
        row["retry_between"] = retry_between
    if cancel_retry:
        if not retry_between:
            raise ValueError("cancelling the retry preview requires an interrupted take")
        row["cancel_retry"] = True
    if uninterrupted:
        if not short_second and (repeat_period in (None, period) and middle_period in (None, period) or pin_first):
            raise ValueError("uninterrupted comparison requires a time slice or packet duration change")
        row["uninterrupted"] = True
    if short_second:
        if (hold_second or pin_first or second_request != 960
                or repeat_period is not None or middle_period is not None):
            raise ValueError("compare slices without other setting changes")
        row["short_second"] = True
    if hold_second:
        if period != 512 or repeat_period is not None or middle_period is not None or pin_first:
            raise ValueError("period lock requires normal negotiation throughout both recordings")
        row["hold_second"] = True
    if pause_held:
        if not hold_second:
            raise ValueError("second pause requires a period hold")
        row["pause_held"] = True
    if middle_period is not None:
        if middle_period not in (128, 256, 512) or second_request != 960 or repeat_period is not None:
            raise ValueError("expected a temporary period within a fixed-request comparison")
        row["middle_period"] = middle_period
    if repeat_period is not None:
        if repeat_period not in (128, 256, 512) or second_request != 960:
            raise ValueError("expected a second private period at the original request")
        row["repeat_period"] = repeat_period
    if pin_first:
        row["pin_first"] = True
    trial(Path(lite).resolve(strict=True), Path(portal).resolve(strict=True), 30, row, profile=True)
    return row
