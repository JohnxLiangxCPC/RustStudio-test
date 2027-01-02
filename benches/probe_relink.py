"""Run the Linux CLI against two disposable PipeWire tones, with brief link cuts."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import signal
import subprocess as sp
import tempfile
import time

from worker_trace_pair import NODES, PORTS, REMOTE, stop, wait_for

ROUTES = {"system": ("test-output:monitor", "ruststudio-system:input"),
          "microphone": ("tone-mic:capture", "ruststudio-mic:input")}


def read_refresh(output, row):
    """Count only frames actually covered by the nonblocking pre-read exchange."""
    from lite_shutdown import probe_coverage, refresh_report
    from pipewire_audio import clock_resets

    totals, outcomes = refresh_report(output)
    for name, summary in totals.items():
        if name not in outcomes:
            raise ValueError("missing refresh outcomes")
        track = row[name]
        missing = sum(track[k] for k in ("expired", "holes", "underrun"))
        resets, = re.findall(rf"^{name}: .* resyncs (\d+), rejected ", output, re.M)
        causes = clock_resets(output, name, int(resets))
        probe_coverage(summary, outcomes[name], 144000, missing, int(resets), causes)
        track["pre_mix_refresh"] = dict(**summary, outcomes=outcomes[name])


def return_span(output, source, first, start, mask):
    """Only the consecutive zero deliveries beginning at this gap belong to the return."""
    retained, = re.findall(rf"^{source} zero packets: (\d+) retained, 0 omitted$", output, re.M)
    packets = re.findall(rf"^{source} zero packet: (\d+) starts (-?\d+) for (\d+) frames, channels ([123])"
                         r"(?:, clock (?:accepted|rejected))?$", output, re.M)
    neighbors = re.findall(rf"^{source} zero cycles: (\d+) packet (\d+) cycle \d+, .*?, "
                           r"next (none|\d+ offset -?\d+)$", output, re.M)
    if not len(packets) == len(neighbors) == int(retained):
        raise ValueError("incomplete one-sided trace")
    previous = -1
    frames = count = 0
    for i, (entry, edge) in enumerate(zip(packets, neighbors, strict=True)):
        position, offset, size, side = map(int, entry)
        sequence = int(edge[1])
        if position != i or int(edge[0]) != i or sequence <= previous:
            raise ValueError("wrong zero packet order")
        previous = sequence
        if sequence != first+count:
            continue
        if (offset != start+frames or not size or side != mask or not edge[2].endswith(" offset 0")):
            raise ValueError("unexpected one-sided packet")
        frames += size
        count += 1
    if not count:
        raise ValueError("missing first one-sided packet")
    return frames, count


def return_read(line, label, index, frames):
    match = re.fullmatch(
        rf"{label} pre-gain readings at the raw return positions after gap {index} had "
        r"(\d+) left-only zeros, (\d+) right-only zeros, (\d+) both zero, (\d+) neither zero, "
        r"(\d+) missing and (\d+) unchecked frames\.", line)
    if not match:
        raise ValueError("wrong pre-gain return identity")
    result = dict(zip(("left", "right", "both", "neither", "missing", "unchecked"),
                      map(int, match.groups()), strict=True))
    if sum(result.values()) != frames:
        raise ValueError("wrong pre-gain frame total")
    return result


def check_return_channels(output, diagnostics, row):
    """Match one raw gap to the first packet received during a staggered return."""
    read = "pre-gain readings at the raw return positions"
    reads = [s for s in diagnostics.splitlines() if read in s]
    if read in output or (reads and not (row.get("trace_fixed") and row["cut"])):
        raise ValueError("unexpected pre-gain return")
    phrase = "longest confirmed one-sided return after a traced gap"
    durations = [s for s in diagnostics.splitlines() if phrase in s]
    if phrase in output or (durations and not (row.get("trace_fixed") and row["cut"])):
        raise ValueError("unexpected return duration")
    prefix = "had all-zero channels in the first packet after a timestamp gap"
    lines = [s for s in diagnostics.splitlines() if prefix in s]
    if prefix in output:
        raise ValueError("channel return advice on stdout")
    if not row.get("trace_fixed") or not row["cut"]:
        if lines:
            raise ValueError("unexpected channel return advice")
        return
    source = row["cut"]
    label = "System audio" if source == "system" else "Microphone"
    (index, packet), = re.findall(rf"^{source} gap native: (\d+) packet (\d+) driver ", output, re.M)
    clock, = re.findall(rf"^{source} gap late: {index} packet {packet} prior .*?, next (accepted|rejected) ",
                        output, re.M)
    if clock != "accepted":
        raise ValueError("expected the first return packet to pass the clock check")
    mask = 2 if row["first_port"] == "FL" else 1
    expected = (f"{label} {prefix}. Retained traces show left only {int(mask == 1)}, "
                f"right only {int(mask == 2)}, both channels 0. First match at gap {index}. "
                "Input clock decisions for these packets were 1 accepted, 0 rejected and 0 unknown. "
                "If unexpected, check the input links for each channel.")
    seq, = re.findall(rf"^{source} zero cycles: (\d+) packet {packet} cycle ", output, re.M)
    (start, length, channels), = re.findall(
        rf"^{source} zero packet: {seq} starts (-?\d+) for (\d+) frames, channels ([123])"
        r"(?:, clock accepted)?$", output, re.M)
    start, length, channels = map(int, (start, length, channels))
    if (lines != [expected] or channels != mask or length <= 0 or row[source]["jumps"] != 1
            or start != 144000-row["continuous_tail"]):
        raise ValueError("silent channel did not match the first return packet")
    frames, count = return_span(output, source, int(packet), start, mask)
    side = "left" if mask == 1 else "right"
    expected = (f"{label} {phrase} measured {frames} all-zero frames on the {side} channel "
                f"(gap {index}, packet count {count}). The next raw packet had nonzero samples on both channels.")
    if durations != [expected]:
        raise ValueError("wrong one-sided duration")
    line, = reads
    row["pre_gain"] = return_read(line, label, index, frames)
    row.update(zero_channels=channels, return_clock=clock, return_frames=frames, return_packets=count)


def check_channels(output, diagnostics, row):
    phrase = "signal in complete 10 ms blocks"
    if phrase in output:
        raise ValueError("unexpected channel diagnostics on stdout")
    lines = [line for line in diagnostics.splitlines() if phrase in line]
    row["channels"] = re.findall(
        rf"^(System audio|Microphone): {phrase}: left only (\d+), right only (\d+), "
        r"both channels in the final (\d+) consecutive blocks\.", diagnostics, re.M)
    if len(lines) != len(row["channels"]):
        raise ValueError("unrecognized channel diagnostics")
    if not row.get("side"):
        if lines:
            raise ValueError("unexpected one-sided signal during stereo control")
        return
    label, left, right, tail = row["channels"][0] if len(lines) == 1 else (None, 0, 0, 0)
    expected = "Microphone" if row["route"] == "microphone" else "System audio"
    affected, opposite = (int(right), int(left)) if row["side"] == "FL" else (int(left), int(right))
    if label != expected or opposite or affected + int(tail) > 300:
        raise ValueError("unexpected input or active channel")
    if row["hold_ms"] is None:
        if affected < 150 or int(tail):
            raise ValueError("expected one-sided signal through the end")
    elif affected < 8 or int(tail) < 100:
        raise ValueError("insufficient one-sided signal or stereo recovery")


def repeated_gaps(output, row, name, missing, runs, offsets):
    """Derive the last gap independently of the CLI's stderr advice."""
    terminal = row["holds"][1] is None
    expected = 1 if terminal else 2
    trace, = re.findall(rf"^{name} gap trace: (\d+) intervals, 0 omitted$", output, re.M)
    raw = [tuple(map(int, values)) for values in re.findall(
        rf"^{name} gap position: (\d+) starts (-?\d+) for (\d+) frames$", output, re.M)]
    if (int(trace) != expected or row[name]["jumps"] != expected or
            [i for i, _, _ in raw] != list(range(expected)) or runs[0] != "2"):
        raise ValueError("expected two distinct mixer gaps and a complete input trace")
    _, first, length = raw[0]
    last = missing - length
    # A terminal gap has no next packet to establish a timestamp jump.
    start = 144000 - last if terminal else raw[1][1]
    tail = 144000 - start - last
    row.update(first_gap=[first, length], last_gap=[start, last], continuous_tail=tail)
    if not (first >= 12000 and 0 < length < 24000 and first + length + 12000 <= start
            and 0 < last < 24000 and (tail == 0 if terminal else tail >= 24000)):
        raise ValueError("unexpected repeated gap bounds")
    if not terminal and last != raw[1][2]:
        raise ValueError("last input gap differs from mixer loss")
    shorter = terminal or row["holds"][1] < row["holds"][0]
    if not (last < length if shorter else last > length):
        raise ValueError("did not exercise the planned ordering of gap sizes")
    widest = (first, length) if shorter else (start, last)
    initial, = re.findall(rf"^{name} first gaps: .*?, mix (\d+), buffered end ", output, re.M)
    if (int(initial) != first or offsets != (str(widest[0]), str(widest[0]))
            or int(runs[1]) != widest[1] or row[name]["widest"] != widest[1]):
        raise ValueError("mix and input gap locations disagree")
    return last, tail


def late_bucket(frames, dequeue, delivery):
    """Return the index for dequeue only, delivery only, both or neither."""
    limit = (frames * 1_000_000_000 + 47999) // 48000 + 2_000_000
    bucket = {(True, False): 0, (False, True): 1, (True, True): 2, (False, False): 3}
    return bucket[dequeue > limit, delivery > limit]


def trace_timing(output, name, count):
    """Reconstruct both intervals on each jump using the previous buffer return as zero."""
    buffers = re.findall(rf"^{name} gap buffer: (\d+) prior (\d+) frames held (\d+) ns, "
                         r"next dequeue (\d+) ns after return$", output, re.M)
    handoffs = re.findall(rf"^{name} gap handoff: (\d+) prior producer (\d+) ns consumer (\d+) ns, "
                          r"next held (\d+) ns producer (\d+) ns consumer (\d+) ns$", output, re.M)
    if len(buffers) != count or len(handoffs) != count:
        raise ValueError("missing or extra gap timing record")
    totals = [0, 0, 0, 0]
    spans = []
    elapsed = []
    for index, (buffer, handoff) in enumerate(zip(buffers, handoffs)):
        entry, frames, prior_hold, after = map(int, buffer)
        pair, producer, consumer, hold, enqueue, receive = map(int, handoff)
        dequeue = prior_hold + after
        delivery = after + hold + enqueue + receive - producer - consumer
        if entry != index or pair != index or not frames or delivery < 0:
            raise ValueError("invalid gap timing record")
        totals[late_bucket(frames, dequeue, delivery)] += 1
        spans.append([frames, dequeue, delivery])
        elapsed.append(after - producer)
    return totals, spans, elapsed


def trace_intervals(output, name, count):
    return trace_timing(output, name, count)[:2]


def check_gap_timing(output, diagnostics, name, label, stats, missing):
    prefix = f"{label} timestamp gaps ("
    lines = [line for line in diagnostics.splitlines() if line.startswith(prefix)]
    jumps = stats["jumps"]
    if prefix in output or len(lines) != int(bool(missing and jumps)):
        raise ValueError("unexpected timestamp advice")
    if not lines:
        return
    match = re.fullmatch(
        rf"{label} timestamp gaps \((\d+)\) with late intervals at dequeue only \((\d+)\), "
        r"delivery only \((\d+)\), both \((\d+)\) or neither \((\d+)\)\. (.+)", lines[0])
    if not match:
        raise ValueError("invalid timestamp advice")
    count, dequeue, delivery, both, neither = map(int, match.groups()[:5])
    stats["timing"] = [dequeue, delivery, both, neither]
    if f"{name} gap trace:" in output:
        totals, stats["intervals_ns"] = trace_intervals(output, name, jumps)
        if totals != stats["timing"]:
            raise ValueError("paired counts disagree with individual gap intervals")
    if count != jumps or sum(stats["timing"]) != jumps:
        raise ValueError("timestamp gap counts do not reconcile")
    for stage, single in (("dequeue", dequeue), ("delivery", delivery)):
        observed, = re.findall(rf"^{name} {stage}: \d+ late intervals, (\d+) with timestamp gaps,",
                               output, re.M)
        if single + both != int(observed):
            raise ValueError(f"{stage} gap timing disagrees with counters")
    hint = {(True, True): "Compare capture", (True, False): "PipeWire callback",
            (False, True): "consumer scheduling", (False, False): "source timestamps"}
    if hint[bool(dequeue + both), bool(delivery)] not in match[6]:
        raise ValueError("unexpected timing advice")


def gap_late_pairs(output, name, stats):
    """Verify adjacent packets and successors without double-counting a shared packet."""
    count = stats["jumps"]
    packets, = re.findall(rf"^{name} input: (\d+) packets,", output, re.M)
    rows = [line for line in output.splitlines() if line.startswith(f"{name} gap late:")]
    following = [line for line in output.splitlines() if line.startswith(f"{name} gap following:")]
    native = re.findall(rf"^{name} gap native: (\d+) packet (\d+) driver ", output, re.M)
    consumers = re.findall(rf"^{name} gap handoff: (\d+) prior producer \d+ ns consumer (\d+) ns, "
                           r"next held \d+ ns producer \d+ ns consumer (\d+) ns$", output, re.M)
    intervals = stats.get("intervals_ns")
    if intervals is None:
        _, intervals = trace_intervals(output, name, count)
    if not len(rows) == len(following) == len(native) == len(consumers) == len(intervals) == count:
        raise ValueError("incomplete late packet pairs")
    pattern = r"(accepted|rejected) \[(\d+), (\d+), (\d+)\]"
    seen = {}
    result = []
    last = 0

    def remember(number, match, group):
        bins = [int(match[k]) for k in range(group + 1, group + 4)]
        value = bins if match[group] == "accepted" else None
        if (value is None and any(bins)) or seen.setdefault(number, value) != value:
            raise ValueError("conflicting late packet counts")
        return value

    for i, line in enumerate(rows):
        index, packet = map(int, native[i])
        handoff, before, after = map(int, consumers[i])
        match = re.fullmatch(rf"{name} gap late: {i} packet {packet} prior {pattern}, next {pattern}, "
                             r"dispatch interval (\d+) ns", line)
        if not match or not (last < packet < int(packets)) or i != index or i != handoff:
            raise ValueError("unmatched late packet pair")
        dispatch = int(match[9])
        if dispatch + after - before != intervals[i][2]:
            raise ValueError("dispatch and delivery disagree")
        pair = dict(packet=packet, dispatch_ns=dispatch, prior=remember(packet - 1, match, 1),
                    next=remember(packet, match, 5))
        prefix = f"{name} gap following: {i} "
        if packet + 1 == int(packets):
            if following[i] != prefix + "unavailable":
                raise ValueError("unexpected successor after final packet")
        else:
            successor = re.fullmatch(rf"{prefix}packet {packet + 1} {pattern}", following[i])
            if not successor:
                raise ValueError("missing or misaligned successor")
            pair["following"] = remember(packet + 1, successor, 1)
        last = packet
        result.append(pair)
    for i, total in enumerate(stats["late"]):
        if sum(bins[i] for bins in seen.values() if bins is not None) > total:
            raise ValueError("late pairs exceed corrected input counts")
    return result


def late_bins(output, name, underrun):
    counts, = re.findall(rf"^{name} late after underrun: (\d+) frames, behind cursor "
                         r"1\.\.=480 (\d+), 481\.\.=2400 (\d+), 2401\.\.=9600 (\d+)$", output, re.M)
    total, near, middle, far = map(int, counts)
    if total != near + middle + far or total > underrun:
        raise ValueError("invalid late input coverage")
    return [near, middle, far]


def repeated_spans(output, row, name, missing, runs, offsets):
    """Require each reconnected input jump to explain one complete mixer gap."""
    count = row[name]["jumps"]
    raw = [tuple(map(int, values)) for values in re.findall(
        rf"^{name} gap position: (\d+) starts (-?\d+) for (\d+) frames$", output, re.M)]
    row[name]["positions"] = raw
    if (not count or [i for i, _, _ in raw] != list(range(count))
            or sum(n for _, _, n in raw) != missing):
        raise ValueError("unexpected number or length of repeated input gaps")
    spans = []
    for _, start, size in raw:
        if size <= 0 or start <= (spans[-1][1] if spans else 12000) or start + size > 120000:
            raise ValueError("invalid repeated input gap bounds")
        spans.append([start, start + size])
    _, first, width = max(raw, key=lambda gap: gap[2])
    if (row[name]["widest"] != width or runs != (str(count), str(width))
            or offsets != (str(first), str(first))):
        raise ValueError("repeated input and mix gaps disagree")
    del row[name]["positions"]
    row[name]["spans"] = spans
    return raw[-1][2], 144000 - spans[-1][1]


def check_shared_spans(output, row):
    system, mic = (row[name]["spans"] for name in ROUTES)
    shared = [(max(a, c), min(b, d)) for a, b in system for c, d in mic
              if max(a, c) < min(b, d)]
    merged = []
    for a, b in sorted(system + mic):
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    row["shared"] = shared
    if sum(b-a for a, b in shared) != row["affected"][3]:
        raise ValueError("shared gaps disagree with the combined loss")
    if sum(b-a for a, b in merged) != row["affected"][0]:
        raise ValueError("incorrect distinct loss across repeated cuts")

    from probe_continuity import interruptions
    if returns := interruptions(output, 144000, row["affected"][0], merged,
                                inputs=dict(system=system, microphone=mic)):
        row["interruptions"] = returns

    # Each forced cut lasts at least 80 ms. Use a 50 ms floor to identify
    # the intended pattern only. Include shorter jumps in every trace and total.
    def cuts(name):
        return [(a, b) for a, b in row[name]["spans"] if b-a >= 2400]

    first = cuts(row["first"])
    other = cuts("microphone" if row["first"] == "system" else "system")
    if row["shape"] == "split":
        if (len(first) != 1 or len(other) != 2 or
                not all(first[0][0] < a < b < first[0][1] for a, b in other)):
            raise ValueError("expected two gaps inside the longer gap")
    elif (len(first) != 2 or len(other) != 2 or
          not all(a < c < b < d for (a, b), (c, d) in
                  [(first[0], other[0]), (other[1], first[1])])):
        raise ValueError("expected two crossings with reversed input order")
    lines = [line for line in output.splitlines() if line.startswith("Shared mix ")]
    if lines != [f"Shared mix trace: {len(shared)} intervals, 0 omitted"] + [
            f"Shared mix gap: {i} starts {a} for {b-a} frames" for i, (a, b) in enumerate(shared)]:
        raise ValueError("shared trace disagrees with input timestamps")
    for title, spans in (("Longest shared gap", shared), ("Longest gap on one or both inputs", merged)):
        a, b = max(spans, key=lambda span: span[1]-span[0])
        if output.splitlines().count(f"{title}: {b-a} stereo frames from {a} at 48000 Hz") != 1:
            raise ValueError("incorrect longest gap")


def check_combined(output, diagnostics, row):
    """Use the two complete loss ranges to check the distinct frame count."""
    shared, = re.findall(r"^Both inputs missing: (\d+) stereo frames$", output, re.M)
    both = int(shared)
    prefix = "Audio was incomplete in "
    lines = [line for line in diagnostics.splitlines() if line.startswith(prefix)]
    if prefix in output:
        raise ValueError("combined loss leaked onto stdout")
    lost = [sum(row[k][v] for v in ("expired", "holes", "underrun")) for k in ROUTES]
    if not min(lost):
        if lines or both:
            raise ValueError("unexpected combined loss on one input")
        return
    system, mic = lost
    affected = sum(lost)-both
    if (both > min(lost) or affected > 144000 or
            lines != [f"{prefix}{affected} of 144000 stereo frames. Only system audio was missing in "
                      f"{system-both}, only the microphone in {mic-both}, and both in {both}."]):
        raise ValueError("combined loss disagrees with audio counters")
    if row.get("event") == "dual":
        spans = [row[k]["span"] for k in ROUTES]
        overlap = max(0, min(b for a, b in spans) - max(a for a, b in spans))
        if both != overlap or ((row["shape"] == "apart") != (both == 0)):
            raise ValueError("combined loss disagrees with gap positions")
        if row["shape"] == "nested" and both != min(lost):
            raise ValueError("expected one gap inside the other")
        if row["shape"] == "partial" and both == min(lost):
            raise ValueError("expected distinct leading and trailing loss")
        if row["trace_fixed"]:
            intervals = re.findall(r"^Shared mix gap: 0 starts (\d+) for (\d+) frames$", output, re.M)
            expected = [(str(max(a for a, b in spans)), str(both))] if both else []
            if intervals != expected:
                raise ValueError("joint loss trace disagrees with recorded spans")
    row["affected"] = [affected, system-both, mic-both, both]


def empty_advice(output, diagnostics, name, label, offsets, width, length):
    """Independently intersect the next packet declaration with both reported ranges."""
    prefix = f"{label} PipeWire empty buffers covered "
    actual = [line for line in diagnostics.splitlines() if line.startswith(prefix)]
    expected = []
    result = None
    if "none" not in offsets and width and length:
        raw, mix = map(int, offsets)
        positions = re.findall(rf"^{name} gap position: (\d+) starts (-?\d+) for (\d+) frames$", output, re.M)
        if positions:
            index, start, frames = max(positions, key=lambda v: int(v[2]))
            if (int(start), int(frames)) != (raw, width):
                raise ValueError("widest input gap disagrees with positions")
            spans = re.findall(rf"^{name} gap native: {index} .*?, empty \d+ chunks (\d+) frames at (-?\d+)$",
                               output, re.M)
            if spans:
                (size, offset), = spans
                at = raw + int(offset)
                left, right = max(at, raw), min(at+int(size), raw+width)
                declared = max(0, right-left)
                shared = max(0, min(right, mix+length)-max(left, mix))
                result = [declared, shared]
                expected.append(f"{prefix}{declared} of {width} frames in the widest input gap. "
                                f"Of those, {shared} also fell in the longest mix gap.")
    if actual != expected or prefix in output:
        raise ValueError("incorrect PipeWire empty buffer advice")
    return result


def playback_hint(output, diagnostics, label, request, sizes, track):
    """Validate the current request independently of the next latency offer."""
    low, high = map(int, sizes)
    expected = bool(track["holes"] and track["jumps"] and 0 < low <= high < request)
    prefix = f"{label}: longest packet"
    messages = [line for line in diagnostics.splitlines() if line.startswith(prefix)]
    message = (f"{label}: longest packet was {high} frames with a {request}-frame request "
               f"({high/48:.2f} ms vs {request/48:.2f} ms requested). Keep your source playing. "
               "Pause other low-latency playback or increase the player's buffer if available. "
               "A larger buffer may add delay.")
    if prefix in output or messages != ([message] if expected else []):
        raise ValueError("unexpected playback hint")
    return dict(request=request, maximum=high, shown=expected)


def check(output, diagnostics, row):
    expected = []
    tails = []
    if row.get("trace_fixed"):
        if "Keeping the first microphone" not in diagnostics:
            raise ValueError("missing microphone constraint")
        if ("stall" not in row and row.get("event") not in ("dual", "dual-repeat")
                and output.splitlines().count("Shared mix trace: 0 intervals, 0 omitted") != 1):
            raise ValueError("missing or unexpected shared loss trace")
    for name, label in (("system", "System audio"), ("microphone", "Microphone")):
        counts, = re.findall(rf"^{name} missing frames: expired (\d+), holes (\d+), underrun (\d+)$",
                             output, re.M)
        total, = re.findall(rf"^{name}: (\d+)/144000 aligned frames, missing (\d+),", output, re.M)
        stamps, = re.findall(rf"^{name} input: \d+ packets, forward gaps (\d+), widest (\d+) frames,", output, re.M)
        runs, = re.findall(rf"^{name}: .*missing runs (\d+), longest (\d+) frames$", output, re.M)
        offsets, = re.findall(rf"^{name} gap offsets: widest input (none|-?\d+), longest missing "
                              r"(none|-?\d+) frames from mix start$", output, re.M)
        sizes, = re.findall(rf"^{name} packet sizes: \d+ raw frames, \d+ rejected frames, min (\d+), max (\d+),",
                            output, re.M)
        expired, holes, underrun = map(int, counts)
        missing = sum(map(int, counts))
        row[name] = dict(expired=expired, holes=holes, underrun=underrun, jumps=int(stamps[0]),
                         widest=int(stamps[1]))
        if row.get("trace_fixed"):
            if output.splitlines().count(f"{name} gap trace: {stamps[0]} intervals, 0 omitted") != 1:
                raise ValueError("missing or incomplete gap trace")
        prefix = f"{label} lost "
        messages = [line for line in diagnostics.splitlines() if line.startswith(prefix)]
        comparison = []
        if "none" not in offsets and missing:
            a, b = map(int, offsets)
            width, length = int(stamps[1]), int(runs[1])
            overlap = max(0, min(a+width, b+length) - max(a, b))
            row[name]["overlap"] = overlap
            comparison.append(f"{prefix}{length} frames in its longest mix gap. The widest input timestamp "
                              f"gap spans {width} frames and overlaps {overlap} of them.")
        if prefix in output or messages != comparison:
            raise ValueError("input and mix gap overlap advice disagrees with offsets")
        empty = empty_advice(output, diagnostics, name, label, offsets, int(stamps[1]), int(runs[1]))
        if empty is not None:
            row[name]["empty_overlap"] = empty
        check_gap_timing(output, diagnostics, name, label, row[name], missing)
        if missing != int(total[1]) or int(total[0]) + missing != 144000:
            raise ValueError("mix counters do not reconcile")
        for value, phrase in ((expired, "were older"), (holes, "were missing inside"),
                              (underrun, "were beyond")):
            values = re.findall(rf"^{label}: (\d+) frames {phrase}", diagnostics, re.M)
            if values != ([str(value)] if value else []):
                raise ValueError("diagnostic mismatch")
        request = row.get("capture_frames", 960) if row.get("fixed") else 960
        row[name]["playback_hint"] = playback_hint(output, diagnostics, label, request, sizes, row[name])
        if holes and int(stamps[0]) > 0 and 0 < int(sizes[0]) <= int(sizes[1]) < 1024:
            expected.append((label, sizes[1], "1024"))
        if "stall" in row:
            continue
        if row["cut"] in (name, "both"):
            last = missing
            if row.get("event") == "repeat":
                last, tail = repeated_gaps(output, row, name, missing, runs, offsets)
            elif row.get("event") == "dual-repeat":
                last, tail = repeated_spans(output, row, name, missing, runs, offsets)
            elif row.get("event") == "terminal":
                if (runs != ("1", str(missing)) or offsets[1] == "none" or
                        int(offsets[1]) + missing != 144000 or not 0 < missing < 48000):
                    raise ValueError("expected one terminal gap")
                tail = 0
            else:
                if (runs != ("1", str(missing)) or stamps != ("1", str(missing))
                        or offsets[0] != offsets[1] or offsets[0] == "none"
                        or not 0 < missing < 24000):
                    raise ValueError("expected one measured gap on the reconnected input")
                first = int(offsets[0])
                if row["cut"] == "both":
                    row[name]["span"] = [first, first + missing]
                else:
                    row["gap_start"] = first
                tail = 144000 - first - missing
                if first < 24000 or tail < 48000:
                    raise ValueError("insufficient coverage around gap")
            if row["cut"] == "both":
                row[name]["continuous_tail"] = tail
            else:
                row["continuous_tail"] = tail
            if tail:
                tails.append(f"{label} last gap lasted {last} frames, followed by {tail} consecutive input frames.")
            else:
                tails.append(f"{label} last gap lasted {last} frames and continued through the end of the probe.")
        elif missing:
            raise ValueError("unexpected gap on connected input")
    check_combined(output, diagnostics, row)
    if row.get("event") == "dual-repeat":
        check_shared_spans(output, row)
    if "stall" in row:
        return
    if ("last gap lasted" in output or
            [line for line in diagnostics.splitlines() if "last gap lasted" in line] != tails):
        raise ValueError("incorrect last gap or continuous input tail")
    row["offers"] = re.findall(r"^(System audio|Microphone): observed packets up to (\d+) frames\. Try a (\d+)-frame",
                               diagnostics, re.M)
    if any(row[k]["expired"] or row[k]["underrun"] for k in ROUTES):
        expected.clear()
    if "Try a " in output or row["offers"] != expected[:1]:
        raise ValueError("unexpected advice output")



def pulse_source(root, env, stack, run, snapshot):
    """One generated source continuously feeds the monitor and the direct mic input."""
    import math
    import struct
    import wave

    path = root / "markers.wav"
    marker = b"".join(struct.pack("<hh", *([round(15000 * math.sin(math.tau * i / 48))] * 2))
                      for i in range(480))
    with wave.open(str(path), "wb") as out:
        out.setparams((2, 2, 48000, 0, "NONE", ""))
        out.writeframes((bytes(24000 * 4) + marker + bytes(23520 * 4)) * 10)
    player = sp.Popen(["pw-play", "--target", "0", "-P",
                       "{ media.class=Audio/Source node.name=markers }", path],
                      cwd=root, env=env, stdout=sp.DEVNULL, stderr=sp.DEVNULL)
    stack.callback(stop, player)
    node, _ = wait_for(player, lambda: snapshot().get("markers"))
    run("pw-cli", "set-param", str(node), "PortConfig", PORTS.replace("Input", "Output"))
    ports = run("pw-link", "-o").decode().splitlines()
    source, = ["markers:" + role for role in ("output", "capture")
               if all("markers:" + role + "_" + side in ports for side in ("FL", "FR"))]
    return source, player


def pulse_ages(output, pairs, row=None):
    from pulse_age import read_mix_ages

    timings = read_mix_ages(output, [(s, m) for _, s, m in pairs])
    if timings is None or timings["summary_ns"]["unavailable"]:
        raise ValueError("missing pulse age")
    if row is not None:
        row["age_summary"] = timings["summary_ns"]
    return timings["pairs_ns"]


def pressure_seconds(output, row, rejected):
    """Recover losses independently of whether a calibrated comparison survived."""
    from stall_profile import shared_frames

    prefix = "Rejected pulse second" if rejected else "Pulse second"
    markers = r", markers (\d+)" if rejected else ""
    pattern = re.compile(rf"{prefix} (\d+): system missing (\d+){markers}, "
                         rf"microphone missing (\d+){markers}(?:, both missing (\d+))?")
    lines = [line for line in output.splitlines() if line.startswith(prefix)]
    if len(lines) != 3:
        raise ValueError("incomplete pulse loss rows")
    shared = shared_frames(output)
    intersections = [0]*3
    for position in shared:
        intersections[position//48000] += 1
    seconds, counts = [], []
    for i, line in enumerate(lines):
        match = pattern.fullmatch(line)
        if not match or match[1] != str(i):
            raise ValueError("invalid pulse loss index")
        values = match.groups()[1:]
        if rejected:
            counts.append([int(values[1]), int(values[3])])
        system, mic = int(values[0]), int(values[2 if rejected else 1])
        both = intersections[i]
        if ((values[-1] is not None and int(values[-1]) != both)
                or both > min(system, mic) or system+mic-both > 48000):
            raise ValueError("inconsistent per-second shared pulse loss")
        seconds.append((i, system, mic))
    for channel, name in enumerate(ROUTES, 1):
        if sum(s[channel] for s in seconds) != sum(row[name][k] for k in ("expired", "holes", "underrun")):
            raise ValueError("pressure losses disagree with mixer")
    row.update(seconds=seconds, shared_by_second=intersections)
    if rejected:
        row["rejected_markers"] = counts
    return seconds


def pressure_boundaries(output, row):
    """Check the first interrupted candidate and short leading guard per detector."""
    from stall_profile import shared_frames

    shared = shared_frames(output)
    result = {}
    for column, name in enumerate(ROUTES, 1):
        complete = sum(s[column] for s in row["seconds"]) == len(shared)
        result[name] = {}
        for kind in ("reset", "guard"):
            prefix = f"Rejected pulse {kind} {name}: "
            values = [line[len(prefix):] for line in output.splitlines() if line.startswith(prefix)]
            if len(values) != 1:
                raise ValueError("missing or duplicate detector boundary")
            if values[0] == "none":
                continue
            if kind == "reset":
                match = re.fullmatch(r"candidate (\d+), last active (\d+), first missing (\d+), "
                                     r"waveform (matched|unmatched), quiet (\d+) of 240", values[0])
                if not match:
                    raise ValueError("invalid detector reset")
                start, last, missing = map(int, match.groups()[:3])
                quiet = missing-last-1
                matched = match[4] == "matched"
                if (not 240 <= start <= last < missing < 144000 or not 0 <= quiet < 240
                        or quiet != int(match[5]) or (matched and not 432 <= last-start+1 <= 528)):
                    raise ValueError("inconsistent detector reset")
                received = range(start-240, missing)
                detail = dict(waveform_matched=matched)
            else:
                match = re.fullmatch(r"last missing (\d+), first active (\d+)", values[0])
                if not match:
                    raise ValueError("invalid leading guard")
                missing, active = map(int, match.groups())
                quiet = active-missing-1
                if active >= 144000 or not 0 <= quiet < 240:
                    raise ValueError("inconsistent leading guard")
                received = range(missing+1, active+1)
                detail = {}
            if (not row["seconds"][missing//48000][column] or (complete and missing not in shared)
                    or not shared.isdisjoint(received)):
                raise ValueError("detector boundary disagrees with shared loss")
            result[name][kind] = dict(detail, missing=missing, quiet=quiet, shared=missing in shared)
    return result


def rejected_pressure_exit(row, code, diagnostics):
    """Only the forced-quantum experiment collects rejected normal-priority reports."""
    return (row.get("event") == "pulses" and row.get("stall") == "pressure" and code == 1
            and (row.get("worker_nice") == 19 or "pressure_quantum" in row)
            and "Incomplete or ambiguous pulse train" in diagnostics and "panicked at" not in diagnostics)


def pressure_rejection(output, diagnostics, row):
    if (row["exit"] != 1 or "Incomplete or ambiguous pulse train" not in diagnostics
            or any(line.startswith(("Input pulses:", "Pulse pair", "Pulse second", "Pulse mix age"))
                   for line in output.splitlines())):
        raise ValueError("unexpected pulse pressure failure")
    pressure_seconds(output, row, True)
    row["boundaries"] = pressure_boundaries(output, row)


def verify_boundary_advice(output, diagnostics, row):
    expected = []
    for name, label in (("system", "System audio"), ("microphone", "Microphone")):
        for kind, point in row.get("boundaries", {}).get(name, {}).items():
            gap = point["gap"]
            if gap["status"] != "unique":
                continue
            event = "reset" if kind == "reset" else "short guard"
            wait = "unavailable" if gap["wait_ns"] is None else f'{gap["wait_ns"]} ns'
            expected.append(f'{label} pulse {event} at missing frame {point["missing"]} overlaps timestamp '
                            f'gap {gap["index"]} ({gap["frames"]} frames). Capture worker runnable wait {wait}.')
    prefix = ("System audio pulse ", "Microphone pulse ")
    if (any(line.startswith(prefix) for line in output.splitlines())
            or [line for line in diagnostics.splitlines() if line.startswith(prefix)] != expected):
        raise ValueError("pulse gap advice disagrees with capture trace")


def check_pulses(output, row):
    pairs = [tuple(map(int, values)) for values in re.findall(
        r"^Pulse pair (\d+): system (\d+), microphone (\d+)$", output, re.M)]
    if row.get("stall") == "pressure":
        seconds = pressure_seconds(output, row, False)
    else:
        seconds = [tuple(map(int, values)) for values in re.findall(
            r"^Pulse second (\d+): system missing (\d+), microphone missing (\d+)(?:, both missing 0)?$",
            output, re.M)]
    if [p[0] for p in pairs] != [0, 1, 2] or [s[0] for s in seconds] != [0, 1, 2]:
        raise ValueError("incomplete calibration trace")
    if not row["trace_fixed"] and " gap trace: " in output:
        raise ValueError("unexpected gap trace")
    delta = [m - s for _, s, m in pairs]
    row.update(offsets=delta, seconds=seconds)
    if "capture_frames" in row:
        row["mix_age_ns"] = pulse_ages(output, pairs, row)
    for channel, name in enumerate(ROUTES, 1):
        expected = sum(row[name][k] for k in ("expired", "holes", "underrun"))
        if sum(s[channel] for s in seconds) != expected:
            raise ValueError("per-second coverage disagrees with probe")
        if any(not i * 48000 <= pair[channel] < (i + 1) * 48000 for i, pair in enumerate(pairs)):
            raise ValueError("marker outside its second")
    if row["cut"]:
        first = row["gap_start"]
        end = 144000 - row["continuous_tail"]
        if not max(pairs[0][1:]) + 480 < first < end < min(pairs[1][1:]):
            raise ValueError("gap overlapped a calibration marker")
        column = 1 if row["cut"] == "system" else 2
        for i, *loss in seconds:
            overlap = max(0, min(end, (i + 1) * 48000) - max(first, i * 48000))
            if loss[column - 1] != overlap:
                raise ValueError("misplaced per-second loss")
    summary = (f"Input pulses: 3 pairs at 48000 Hz, system {pairs[0][1]}..{pairs[-1][1]}, "
               f"mic minus system first {delta[0]}, last {delta[-1]}, min {min(delta)}, "
               f"max {max(delta)}, change {delta[-1] - delta[0]} frames")
    if output.splitlines().count(summary) != 1:
        raise ValueError("incorrect calibration summary")


def check_rejected(output, diagnostics, row):
    if (row["exit"] != 1 or "Input pulses:" in output or "Pulse pair " in output
            or "Pulse second " in output):
        raise ValueError("invalid calibration published a comparison")
    if row["fault"] == "mask":
        if "Incomplete or ambiguous pulse train" not in diagnostics:
            raise ValueError("missing pulse rejection")
        check(output, diagnostics, row)
        rows = [tuple(map(int, values)) for values in re.findall(
            r"^Rejected pulse second (\d+): system missing (\d+), markers (\d+), "
            r"microphone missing (\d+), markers (\d+)(?:, both missing 0)?$", output, re.M)]
        row["detectors"] = rows
        loss = 144000 - row["continuous_tail"] - row["gap_start"]
        middle = (1, loss, 0, 0, 1) if row["cut"] == "system" else (1, 0, 1, loss, 0)
        if rows != [(0, 0, 1, 0, 1), middle, (2, 0, 1, 0, 1)]:
            raise ValueError("unexpected independent marker counts")
    else:
        phrase = ("The microphone route changed." if row["fault"] == "replace"
                  else "Check the original microphone source,")
        if phrase not in diagnostics or (output and not output.startswith("Interrupted pulse probe:")):
            raise ValueError("expected identity failure without a completed report")
        row["interrupted_prefix"] = bool(output)


def trial(binary, row):
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        env = dict(os.environ, XDG_RUNTIME_DIR=str(root), PIPEWIRE_RUNTIME_DIR=str(root),
                   PIPEWIRE_REMOTE=REMOTE)

        def run(*args):
            return sp.check_output(args, env=env, cwd=root, stderr=sp.DEVNULL, timeout=3)

        def snapshot():
            return {v["info"]["props"]["node.name"]: (v["id"], v["info"]["props"]["object.serial"])
                    for v in json.loads(run("pw-dump")) if v["type"] == "PipeWire:Interface:Node"}

        pulses = row.get("event") == "pulses"

        def graph():
            nodes = snapshot()
            names = (*NODES, "test-output", "tone-mic", "tone-player")
            if pulses:
                names += ("markers",)
            return {n: nodes[n] for n in names} if all(n in nodes for n in names) else None

        def link(source, destination, *options):
            for side in ("FL", "FR"):
                run("pw-link", *options, source + "_" + side, destination + "_" + side)

        def recreate_microphone():
            # Give the replacement the same public name and tone, but a fresh serial.
            properties = ('{ factory.name = audiotestsrc node.name = tone-mic media.class = Audio/Source '
                          'node.group = pipewire.dummy node.driver = false object.linger = true '
                          'audio.channels = 2 audio.rate = 48000 audio.position = "FL,FR" '
                          'node.param.Props = { live = false frequency = 440.0 volume = 0.5 } '
                          'node.param.PortConfig = ' + PORTS.replace("direction: Input", "direction: Output") + ' }')
            run("pw-cli", "create-node", "adapter", properties)
            new = wait_for(daemon, lambda: snapshot().get("tone-mic"))
            if new[1] == initial["tone-mic"][1]:
                raise ValueError("expected a fresh synthetic source")
            return new

        def challenge_route():
            # The capture port may close while pw-link is still negotiating.
            result = sp.run(["pw-link", "tone-player:capture_FL", "ruststudio-mic:input_FL"],
                            cwd=root, env=dict(env, LC_ALL="C"), capture_output=True, timeout=3)
            row["link_exit"] = result.returncode
            if result.returncode and (result.returncode != 255 or
                                      result.stderr.strip() != b"failed to link ports: Invalid argument"):
                result.check_returncode()

        def hide_source():
            objects = json.loads(run("pw-dump"))
            clients = [v["id"] for v in objects if v["type"] == "PipeWire:Interface:Client"
                       and v["info"]["props"].get("pipewire.sec.pid") == cli.pid]
            if len(clients) != 1 or graph() != initial or cli.poll() is not None:
                raise ValueError("expected the private probe client")
            client, source = str(clients[0]), str(initial["markers" if pulses else "tone-mic"][0])
            run("pw-cli", "--", "permissions", client, source, "-----")
            # The probe can exit before a second pw-cli could read back the permissions.
            # Verify the expected denial through the probe's typed error instead.

        row["stage"] = "daemon"
        config = Path(__file__).with_name("pipewire-audio.conf").resolve()
        pulse_period = pulses and "capture_frames" in row
        profiling = pulse_period or "stall" in row or "separate" in row
        if profiling:
            marker = "{ name = libpipewire-module-metadata }"
            text = config.read_text()
            if "separate" in row:
                from probe_drivers import configure
                text = configure(text, row["separate"], row.get("quantum"),
                                 primary_quantum=row.get("primary_quantum"))
                if "first_period" in row:
                    from dual_driver_load import registration
                    text = registration(text, row["first_period"])
            config = root / "profile.conf"
            config.write_text(text.replace(marker, marker + "\n    { name = libpipewire-module-profiler }"))
        daemon = sp.Popen(["pipewire", "-c", config],
                          env=env, cwd=root, stdout=sp.DEVNULL, stderr=sp.DEVNULL)
        stack.callback(stop, daemon)
        wait_for(daemon, (root / REMOTE).is_socket)
        if "pressure_quantum" in row:
            # This remote lives in the trial's temporary directory.
            run("pw-metadata", "-r", REMOTE, "-n", "settings", "0", "clock.force-quantum",
                str(row["pressure_quantum"]))
        if row.get("stall") == "pressure":
            from probe_pressure import prepare
            row["stage"] = "prepare-pressure"
            load = prepare(row, stack, root)
        if row.get("stall") in ("series", "dual-load"):
            from cut_pressure import Load
            period = row["quantum"] if row["stall"] == "dual-load" else row["pressure_quantum"]
            nice = row.get("encoder_nice") if row["stall"] == "dual-load" else None
            inherited = row["stall"] == "dual-load" and row.get("inherited", False)
            # For unpinned Load the third argument enables the external encoder.
            load = Load(stack, row["slot"], inherited or row["shared_cpu"], period,
                        unpinned=inherited, encoder_nice=nice)
            epoch = time.monotonic_ns()
            env["RUSTSTUDIO_MIX_EPOCH_NS"] = str(epoch)
        mic = "tone-mic:capture"
        if pulses:
            row["stage"] = "markers"
            mic, player = pulse_source(root, env, stack, run, snapshot)
        link(mic if pulses else "tone-player:capture", "test-output:playback")
        if profiling:
            raw = stack.enter_context(tempfile.TemporaryFile(mode="w+"))
            profile = sp.Popen(["pw-profiler", "-J", "-r", REMOTE], env=env, cwd=root,
                               stdout=raw, stderr=sp.DEVNULL)
            stack.callback(stop, profile)
        row["stage"] = "open"
        seconds = row.get("seconds", 3)
        command = [binary, "probe-audio", "--system-and-mic", "--seconds", str(seconds)]
        if "drain" in row:
            env["RUSTSTUDIO_TEST_CONSUMER_MS"] = str(row["hold_ms"])
            if row["drain"]:
                env["RUSTSTUDIO_TEST_DRAIN"] = "1"
        if row.get("fixed"):
            command.append("--same-microphone")
            if "capture_frames" in row:
                command.extend(["--audio-frames", str(row["capture_frames"])])
        if pulses:
            command.append("--trace-pulses")
        if row.get("trace_fixed") or row.get("event") == "repeat":
            command.append("--trace-gaps")

        def open_probe(source):
            cli = sp.Popen(command, env=env, cwd=root, text=True, stdout=sp.PIPE, stderr=sp.PIPE)
            stack.callback(stop, cli)
            nodes = wait_for(cli, graph)
            for name in NODES:
                run("pw-cli", "set-param", str(nodes[name][0]), "PortConfig", PORTS)
            # Keep the marker player and playback sink running in both arms.
            direct = row.get("pulse_path") == "direct"
            system_source = source if direct else "test-output"
            link(mic if direct else ROUTES["system"][0], ROUTES["system"][1])
            link(mic if pulses else source + ":capture", ROUTES["microphone"][1])

            def active():
                links = [v["info"] for v in json.loads(run("pw-dump"))
                         if v["type"] == "PipeWire:Interface:Link" and v["info"]["state"] == "active"]
                return all(sum(edge["output-node-id"] == nodes[name][0] and
                               edge["input-node-id"] == nodes[target][0] for edge in links) == 2
                           for name, target in zip((system_source, source), NODES, strict=True))

            wait_for(cli, active)
            if "capture_frames" in row:
                props = {v["id"]: v["info"]["props"] for v in json.loads(run("pw-dump"))
                         if v["type"] == "PipeWire:Interface:Node"}
                request = f'{row["capture_frames"]}/48000'
                for name in NODES:
                    node, serial = nodes[name]
                    if (props[node]["object.serial"] != serial or props[node].get("node.latency") != request):
                        raise ValueError("capture latency request missing on a pinned input")
            return cli, nodes

        started = time.monotonic_ns()
        cli, initial = open_probe("markers" if pulses else "tone-mic")
        event = row.get("event")
        source_lost = event in ("hide", "hide-unlinked", "remove")
        late = event in ("remove", "hide-unlinked")
        if pulse_period and "stall" not in row:
            from probe_drivers import verify
            row["stage"] = "pulse-period"
            time.sleep(.3)
            before = snapshot()
            lower = time.monotonic_ns()
            time.sleep(2)
            upper = time.monotonic_ns()
            if graph() != initial or snapshot().get("Dummy-Driver") != before["Dummy-Driver"]:
                raise ValueError("changed pulse graph")
            profile.send_signal(signal.SIGINT)
            if profile.wait(timeout=3):
                raise RuntimeError("pulse profiler exit")
            raw.seek(0)
            options = dict(separate="shared")
            verify(json.load(raw), lower, upper, before, options)
            row["drivers"] = options["drivers"]
        elif row.get("stall") == "dual-load":
            from dual_driver_load import observe
            from probe_drivers import DRIVERS
            row["stage"] = "dual-load"
            before = snapshot()

            def toggle(detach):
                link(*ROUTES[row["cut"]], *(["-d"] if detach else []))

            observations = observe(cli, daemon, load, row, toggle)
            after = snapshot()
            if graph() != initial or any(before.get(k) != after.get(k) for k in DRIVERS):
                raise ValueError("changed driver or stream during relink")
        elif "separate" in row:
            from probe_drivers import DRIVERS, verify, window
            row["stage"] = "drivers"
            before = snapshot()
            if "switch" in row:
                from probe_drivers import switch_window
                windows = switch_window(cli, run, row)
                lower, upper = windows[0][0], windows[-1][1]
            else:
                lower, upper = window(cli, row)
            after = snapshot()
            if graph() != initial or any(before.get(k) != after.get(k) for k in DRIVERS):
                raise ValueError("changed driver or source identity")
            profile.send_signal(signal.SIGINT)
            if profile.wait(timeout=3):
                raise RuntimeError("profiler exit")
            raw.seek(0)
            observed = verify(json.load(raw), lower, upper, before, row)
            if "switch" in row:
                from probe_drivers import INPUTS, switch_summary
                for name, node in zip(INPUTS, NODES, strict=True):
                    row["drivers"][name]["phases"] = switch_summary(
                        observed[name], node, windows, row["switch"])
        elif row.get("stall") == "series":
            from probe_schedule import observe
            row["stage"] = "observe-seconds"
            before = snapshot()
            samples = observe(cli, load, seconds)
            row["load"] = load.summary
            if graph() != initial or snapshot().get("Dummy-Driver") != before["Dummy-Driver"]:
                raise ValueError("changed source or driver during timed probe")
        elif row.get("stall") == "pressure":
            from probe_pressure import measure
            row["stage"] = "pressure"
            before = snapshot()
            lower, upper = measure(cli, row, load)
            if graph() != initial or snapshot().get("Dummy-Driver") != before["Dummy-Driver"]:
                raise ValueError("changed source or driver during pressure")
        elif "stall" in row:
            row["stage"] = "stall"
            time.sleep(.4)
            lower = time.monotonic_ns()
            time.sleep(.6)
            child = {"probe": cli, "daemon": daemon, "control": None}[row["stall"]]
            pause = None
            if child is not None:
                begin = time.monotonic_ns()
                child.send_signal(signal.SIGSTOP)
                try:
                    state = Path(f"/proc/{child.pid}/status")
                    wait_for(child, lambda: re.search(r"^State:\s+T ", state.read_text(), re.M))
                    stopped = time.monotonic_ns()
                    time.sleep(row["hold_ms"] / 1000)
                    row["stopped_ns"] = time.monotonic_ns() - stopped
                finally:
                    child.send_signal(signal.SIGCONT)
                if child is daemon:
                    pause = (begin, time.monotonic_ns())
            time.sleep(.8)
            upper = time.monotonic_ns()
            if graph() != initial:
                raise ValueError("unexpected source change during stall")
        elif row.get("fault") in ("replace", "hide", "remove"):
            row["stage"] = row["fault"]
            # Even if the three markers have already arrived, the original
            # source must remain verifiable until probe shutdown.
            time.sleep(2.65)
            if row["fault"] in ("replace", "remove"):
                link(mic, ROUTES["microphone"][1], "-d")
                if row["fault"] == "replace":
                    challenge_route()
                else:
                    stop(player)
                    wait_for(daemon, lambda: "markers" not in snapshot())
            else:
                hide_source()
        elif row.get("side"):
            row["stage"] = "channel"
            time.sleep(.95)
            ports = [port + "_" + row["side"] for port in ROUTES[row["route"]]]
            run("pw-link", "-d", *ports)
            if row["hold_ms"] is not None:
                time.sleep(row["hold_ms"] / 1000)
                run("pw-link", *ports)
            if graph() != initial:
                raise ValueError("source changed during channel trial")
        elif event == "return-channel" and row["cut"]:
            row["stage"] = "return-channel"
            time.sleep(.85)
            route = ROUTES[row["cut"]]
            link(*route, "-d")
            time.sleep(.12)
            first = row["first_port"]
            for side in (first, "FR" if first == "FL" else "FL"):
                if side != first:
                    time.sleep(.06)
                run("pw-link", *(port + "_" + side for port in route))
            if graph() != initial:
                raise ValueError("changed graph after channel return")
        elif event == "dual-repeat":
            row["stage"] = "dual-repeat"
            first = ROUTES[row["first"]]
            second, = (route for route in ROUTES.values() if route != first)
            time.sleep(.65)
            if row["shape"] == "split":
                link(*first, "-d")
                time.sleep(.08)
                for hold in (.08, .14):
                    link(*second, "-d")
                    time.sleep(hold)
                    link(*second)
                    time.sleep(.12)
                link(*first)
            else:
                for a, b in ((first, second), (second, first)):
                    link(*a, "-d")
                    time.sleep(.09)
                    link(*b, "-d")
                    time.sleep(.11)
                    link(*a)
                    time.sleep(.09)
                    link(*b)
                    time.sleep(.18)
            if graph() != initial:
                raise ValueError("changed graph after repeated dual cuts")
        elif event == "dual":
            row["stage"] = "dual"
            time.sleep(.85)
            first = ROUTES[row["first"]]
            second, = (route for route in ROUTES.values() if route != first)
            link(*first, "-d")
            time.sleep(.08)
            if row["shape"] == "apart":
                link(*first)
                time.sleep(.18)
                link(*second, "-d")
                time.sleep(.10)
                link(*second)
            else:
                link(*second, "-d")
                time.sleep(.10)
                a, b = (second, first) if row["shape"] == "nested" else (first, second)
                link(*a)
                time.sleep(.08)
                link(*b)
            if graph() != initial:
                raise ValueError("changed graph after dual cut")
        elif event == "repeat":
            started = time.monotonic()
            route = ROUTES[row["cut"]]
            for index, hold in enumerate(row["holds"]):
                row["stage"] = f"cut-{index + 1}"
                due = .6 if index == 0 else (2.9 if hold is None else 1.65)
                time.sleep(max(0, started + due - time.monotonic()))
                link(*route, "-d")
                if hold is not None:
                    time.sleep(hold / 1000)
                    link(*route)
                if graph() != initial:
                    raise ValueError("unexpected source change between interruptions")
        elif event == "terminal":
            row["stage"] = event
            time.sleep(2.55)
            link(*ROUTES[row["cut"]], "-d")
            if graph() != initial:
                raise ValueError("unexpected source change before probe end")
        elif late:
            row["stage"] = event
            # Stop delivery with less than one stall timeout left in the probe.
            time.sleep(2.55)
            link(*ROUTES["microphone"], "-d")
            time.sleep(row["hold_ms"] / 1000)
            start = time.monotonic()
            if event == "remove":
                if graph() != initial or cli.poll() is not None:
                    raise ValueError("private microphone changed before removal")
                run("pw-cli", "destroy", str(initial["tone-mic"][0]))
                if "tone-mic" in snapshot():
                    raise ValueError("source still visible after removal")
            else:
                hide_source()
        elif event == "hide":
            row["stage"] = event
            time.sleep(.95)
            hide_source()
        elif event == "conflict":
            row["stage"] = event
            time.sleep(.95)
            challenge_route()
        elif row["cut"]:
            row["stage"] = "relink"
            time.sleep(1.30 if row.get("fault") == "mask" else .95)
            route = ROUTES[row["cut"]]
            if pulses and row["cut"] == "microphone":
                route = (mic, route[1])
            link(*route, "-d")
            time.sleep(row["hold_ms"] / 1000)
            if event == "replace":
                # The first changed channel must stop the probe. Its other port may already be gone.
                challenge_route()
            elif event == "switch":
                link("tone-player:capture", route[1])
            else:
                link(*route)
            if event != "replace" and graph() != initial:
                raise ValueError("source identity changed")
        row["stage"] = "report"
        output, diagnostics = cli.communicate(timeout=seconds + 5 if "seconds" in row else 6)
        finished = time.monotonic_ns()
        row["exit"] = cli.returncode
        if ("Keeping the first microphone" in diagnostics) != row.get("fixed", False):
            raise ValueError("unexpected pin policy")
        if "seconds" in row:
            from probe_continuity import summarize
            row["elapsed_ns"] = time.monotonic_ns() - started
            if cli.returncode or row["elapsed_ns"] < seconds * 1_000_000_000:
                raise ValueError("incomplete timed probe")
            row.update(summarize(output, seconds))
            if row.get("stall") == "dual-load":
                from dual_driver_load import match
                profile.send_signal(signal.SIGINT)
                if profile.wait(timeout=3):
                    raise RuntimeError("dual driver profiler exit")
                raw.seek(0)
                match(output, epoch, row, observations, json.load(raw), before)
            elif row.get("stall") == "series":
                from probe_schedule import match
                profile.send_signal(signal.SIGINT)
                if profile.wait(timeout=3):
                    raise RuntimeError("series profiler exit")
                raw.seek(0)
                match(output, epoch, row, samples, json.load(raw), before)
            if "separate" in row:
                from probe_drivers import packet_sizes
                packet_sizes(output, row)
                if "primary_quantum" in row:
                    from dual_driver_load import packet_periods
                    row["packets"] = packet_periods(row)
                if "switch" in row:
                    from probe_drivers import (check_packet_order, check_size_advice,
                                               check_switch_packets, join_switch_gaps, size_clocks)
                    check_switch_packets(row)
                    check_packet_order(output, row, observed)
                    join_switch_gaps(output, row, observed)
                    size_clocks(output, row)
                    check_size_advice(output, diagnostics, row)
            row["stage"] = "complete"
            return
        if row.get("fault"):
            row["stage"] = "rejection"
            check_rejected(output, diagnostics, row)
            if row.get("recover"):
                row["stage"] = "reopen"
                wait_for(daemon, lambda: not set(NODES).intersection(snapshot()))
                if row["fault"] == "remove":
                    mic, player = pulse_source(root, env, stack, run, snapshot)
                    link(mic, "test-output:playback")
                fresh, latest = open_probe("markers")
                if any(initial[n][1] == latest[n][1] for n in NODES):
                    raise ValueError("old capture node reused")
                if any(initial[n] != latest[n] for n in ("tone-player", "tone-mic", "test-output")):
                    raise ValueError("unrelated graph node changed")
                changed = initial["markers"][1] != latest["markers"][1]
                if changed != (row["fault"] == "remove"):
                    raise ValueError("unexpected marker source identity")
                row["reopened"] = "same-name replacement" if changed else "original"
                row["stage"] = "recalibration"
                output, diagnostics = fresh.communicate(timeout=6)
                if (fresh.returncode or "Keeping the first microphone" not in diagnostics
                        or "Rejected pulse" in output or "Interrupted pulse" in output):
                    raise ValueError("fresh calibration did not complete cleanly")
                result = dict(cut=None, trace_fixed=row["trace_fixed"])
                check(output, diagnostics, result)
                check_pulses(output, result)
                if any(result[route]["jumps"] for route in ROUTES):
                    raise ValueError("timestamp jump in new probe")
                row["recovery"] = dict(offsets=result["offsets"], seconds=result["seconds"])
            row["stage"] = "complete"
            return
        if late:
            row["elapsed_ms"] = round((time.monotonic() - start) * 1000)
        if row.get("fixed") and (source_lost or event in ("conflict", "replace")):
            row["reason"] = next((kind for kind, phrase in (
                ("route", "The microphone route changed."),
                ("unverified", "Check the original microphone source,"),
                ("removed", "The original microphone is no longer available."),
                ("denied", "PipeWire audio access denied."),
            ) if phrase in diagnostics), "unknown")
            if (cli.returncode != 1 or output or row["reason"] !=
                    ("unverified" if source_lost else "route")):
                raise ValueError("probe did not reject the changed input as expected")
            row["stage"] = "reopen"
            # Keep the same daemon. A new command can select a different source,
            # or use the original one after the restricted client disconnects.
            source = "tone-mic" if source_lost else "tone-player"
            wait_for(daemon, lambda: not set(NODES).intersection(snapshot()))
            expected = {k: v for k, v in initial.items() if k not in NODES}
            if event == "remove":
                expected["tone-mic"] = recreate_microphone()
            fresh, latest = open_probe(source)
            if any(initial[n][1] == latest[n][1] for n in NODES) or any(
                    latest[n] != value for n, value in expected.items()):
                raise ValueError("unexpected capture or source identity after reopening")
            output, diagnostics = fresh.communicate(timeout=6)
            if fresh.returncode or "Keeping the first microphone" not in diagnostics:
                raise RuntimeError("new pinned probe failed")
            recovery = dict(cut=None, trace_fixed=row.get("trace_fixed", False))
            check(output, diagnostics, recovery)
            row["reopened"] = "original" if source_lost else "alternate"
            if event == "remove":
                row["reopened"] = "same-name replacement"
            row["stage"] = "complete"
            return
        rejected = rejected_pressure_exit(row, cli.returncode, diagnostics)
        if cli.returncode and not rejected:
            panic = re.search(r"panicked at (apps/studio-cli/src/[\w/.-]+\.rs:\d+:\d+):", diagnostics)
            if panic:
                raise RuntimeError(f"probe panicked at {panic[1][-72:]}")
            raise RuntimeError("probe failed")
        if "stall" in row:
            profile.send_signal(signal.SIGINT)
            if profile.wait(timeout=3):
                raise RuntimeError("profiler exit")
            raw.seek(0)
            records = json.load(raw)
            if row["stall"] == "pressure":
                from probe_pressure import require_complete_trace
                require_complete_trace(output, row, records, lower, upper, before,
                                       probe_window=(started, finished) if pulses else None)
        if event == "channels":
            check_channels(output, diagnostics, row)
        check(output, diagnostics, row)
        if event == "return-channel":
            check_return_channels(output, diagnostics, row)
        if rejected:
            pressure_rejection(output, diagnostics, row)
        if "stall" in row:
            from stall_profile import compare
            row["stage"] = "profile"
            if row["stall"] == "pressure":
                from probe_pressure import profile_pressure
                profile_pressure(output, row, records, lower, upper, before,
                                 probe_window=(started, finished) if pulses else None)
                verify_boundary_advice(output, diagnostics, row)
            else:
                compare(output, row, records, lower, upper, pause)
        if "stall" in row or event == "repeat":
            from stall_profile import verify_waits
            row["stage"] = "worker-waits"
            verify_waits(output, diagnostics, row)
        if row.get("reads"):
            from stall_reads import annotate
            row["stage"] = "read-timing"
            annotate(output, row)
            row["stage"] = "pre-mix-refresh"
            read_refresh(output, row)
            if "drain" in row:
                (block, held, drain), = re.findall(r"^Consumer stall: block (\d+) for (\d+) ns, drain (true|false)$", output, re.M)
                row.update(block=int(block), held_ns=int(held))
                if int(block) < 100 or drain != str(row["drain"]).lower() or int(held) < row["hold_ms"] * 1_000_000:
                    raise ValueError("invalid consumer pause")
        if pulses and not rejected:
            row["stage"] = "calibration"
            check_pulses(output, row)
        if pulses and row.get("stall") == "pressure":
            from recording_xrun_windows import pressure_window, records as read_records, report
            row["stage"] = "compare-windows"
            raw.seek(0)
            row["window"] = pressure_window(report(output, read_records(raw)), row)
        row["stage"] = "complete"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--identity", action="store_true")
    mode.add_argument("--pulse-consumer", action="store_true")
    mode.add_argument("--pulse-reads", action="store_true",
                      help="join shared losses outside timestamp gaps to the actual pulse mix reads")
    mode.add_argument("--pulse-contention", action="store_true",
                      help="retain separate detector counts when lowered priority interrupts calibration")
    mode.add_argument("--pulse-pressure", action="store_true",
                      help="compare pinned pulse timing before and under shared-CPU encoding load")
    mode.add_argument("--pulse-paths", action="store_true",
                      help="compare the monitor path with two direct links from one marker source")
    mode.add_argument("--pulse-periods", action="store_true",
                      help="compare calibrated pulse pairs at three pinned capture requests")
    mode.add_argument("--identity-periods", action="store_true",
                      help="verify fixed source failure and reopening for each capture frame request")
    mode.add_argument("--channels", action="store_true")
    mode.add_argument("--return-channels", action="store_true", help="restore one port before its sibling")
    mode.add_argument("--clock-groups", action="store_true")
    mode.add_argument("--clock-periods", action="store_true")
    mode.add_argument("--clock-switch", action="store_true")
    mode.add_argument("--clock-phase", action="store_true")
    mode.add_argument("--continuity", type=int, choices=(5, 3600))
    mode.add_argument("--profile-stalls", action="store_true")
    mode.add_argument("--pressure-periods", action="store_true",
                      help="compare pinned 960, 1024 and 2048 frame requests on the encoder CPU")
    mode.add_argument("--profile-pressure", action="store_true",
                      help="compare two connected inputs with idle, separate and shared encoder placement")
    mode.add_argument("--tails", action="store_true")
    mode.add_argument("--dual-repeat", action="store_true", help="two shared gaps in a single probe")
    mode.add_argument("--dual", action="store_true", help="overlapping and separate input cuts")
    mode.add_argument("--repeat", action="store_true")
    mode.add_argument("--pulses", action="store_true")
    mode.add_argument("--reject-pulses", action="store_true")
    mode.add_argument("--recover-pulses", action="store_true")
    parser.add_argument("--trace-fixed", action="store_true",
                        help="trace gaps on probes that must keep their first microphone")
    args = parser.parse_args()
    if args.trace_fixed and not (args.identity or args.repeat):
        parser.error("--trace-fixed requires --identity or --repeat")
    if args.clock_phase:
        rows = [dict(seconds=6, separate="shared", switch=(512, 1024, 256, 512),
                     extra_ms=delay, fixed=True, trace_fixed=True, cut=None)
                for delay in range(0, 20, 2)]
    elif args.clock_switch:
        rows = [dict(seconds=6, separate=group, switch=(512, a, b, 512),
                     fixed=True, trace_fixed=True, cut=None)
                for group in ("shared", "microphone") for a, b in ((512, 512), (256, 1024), (1024, 256))]
    elif args.clock_periods:
        rows = [dict(seconds=5, separate=group, quantum=quantum, fixed=True, trace_fixed=True, cut=None)
                for quantum in (256, 1024) for group in ("microphone", "system")]
    elif args.clock_groups:
        rows = [dict(seconds=5, separate=group, fixed=True, trace_fixed=True, cut=None)
                for group in ("shared", "microphone", "system")]
    elif args.continuity:
        rows = [dict(seconds=args.continuity, fixed=True, cut=None)]
    elif args.pressure_periods:
        from probe_pressure import periods
        rows = periods()
    elif args.profile_pressure:
        from probe_pressure import cases
        rows = cases()
    elif args.profile_stalls:
        rows = [dict(stall=kind, fixed=True, trace_fixed=True, cut=None, hold_ms=hold)
                for hold in (55, 95) for kind in ("control", "probe", "daemon")]
    elif args.recover_pulses:
        rows = [dict(event="pulses", fixed=True, cut="microphone", trace_fixed=trace,
                     hold_ms=300, fault=fault, recover=True)
                for trace in (False, True) for fault in ("mask", "replace", "hide", "remove")]
    elif args.reject_pulses:
        rows = [dict(event="pulses", fixed=True, cut=cut, trace_fixed=trace, hold_ms=300, fault=fault)
                for trace in (False, True)
                for fault, cut in (("mask", "system"), ("mask", "microphone"),
                                   ("replace", "microphone"), ("hide", "microphone"))]
    elif args.pulse_consumer:
        rows = [dict(event="pulses", stall="pressure", fixed=True, trace_fixed=True,
                     cut=None, capture_frames=frames, mode="shared", worker_nice=0,
                     hold_ms=hold, drain=True, reads=True, attempt=i)
                for i, (frames, hold) in enumerate(((960, 95), (960, 145), (1024, 95),
                                                   (1024, 145), (2048, 95), (2048, 145)), 1)]
    elif args.pulse_contention or args.pulse_reads:
        from probe_pressure import periods
        rows = [dict(row, event="pulses", reads=args.pulse_reads) for row in periods()]
    elif args.pulse_pressure:
        # Match each frame request at normal priority, then reverse the
        # run order on the other logical CPU. Never change the daemon.
        block = [(frames, mode) for frames in (960, 1024, 2048) for mode in ("idle", "shared")]
        rows = [dict(event="pulses", fixed=True, cut=None, trace_fixed=True, capture_frames=frames,
                     stall="pressure", mode=mode, worker_nice=0, attempt=i)
                for i, (frames, mode) in enumerate(block + block[::-1], 1)]
    elif args.pulse_paths:
        rows = [dict(event="pulses", fixed=True, cut=None, trace_fixed=True, capture_frames=frames,
                     pulse_path=path)
                for frames in (960, 1024, 2048)
                for path in (("direct", "monitor") if frames == 1024 else ("monitor", "direct"))]
    elif args.pulse_periods:
        rows = [dict(event="pulses", fixed=True, cut=None, trace_fixed=trace, capture_frames=frames)
                for trace in (False, True) for frames in ((2048, 1024, 960) if trace else (960, 1024, 2048))]
    elif args.pulses:
        rows = [dict(event="pulses", fixed=True, cut=cut, trace_fixed=trace, hold_ms=120)
                for trace in (False, True) for cut in (None, "system", "microphone")]
    elif args.dual_repeat:
        rows = [dict(cut="both", event="dual-repeat", first=source, shape=shape,
                     fixed=True, trace_fixed=True)
                for shape in ("split", "cross") for source in ROUTES]
    elif args.dual:
        rows = [dict(cut=None), dict(cut="microphone", hold_ms=120)]
        rows.extend(dict(cut="both", event="dual", first=source, shape=shape,
                         fixed=True, trace_fixed=source == "microphone")
                    for shape in ("apart", "partial", "nested") for source in ROUTES)
    elif args.repeat:
        rows = [dict(cut=None)]
        rows.extend(dict(event="repeat", cut=route, holds=holds)
                    for holds in ((160, 25), (25, 160), (280, None)) for route in ROUTES)
    elif args.return_channels:
        rows = [dict(event="return-channel", cut=None, fixed=True, trace_fixed=True)]
        rows.extend(dict(event="return-channel", cut=source, first_port=side, fixed=True, trace_fixed=trace)
                    for source in ROUTES for side in ("FL", "FR") for trace in (False, True))
    elif args.channels:
        rows = [dict(event="channels", fixed=True, cut=None)]
        rows.extend(dict(event="channels", fixed=True, cut=None, route=route, side=side, hold_ms=hold)
                    for route in ROUTES for side in ("FL", "FR") for hold in (120, None))
    elif args.identity_periods:
        rows = [dict(fixed=True, event=event, cut=None if event == "hide" else "microphone",
                     hold_ms=25, capture_frames=frames, trace_fixed=event == "remove")
                for frames in (960, 1024, 2048) for event in ("replace", "hide", "remove")]
    elif args.identity:
        rows = [dict(fixed=fixed, event=event, cut="microphone", hold_ms=25)
                for fixed, event in [(True, "reconnect"), (False, "switch"), (True, "replace")]]
        rows.extend(dict(fixed=True, event=event, cut=None) for event in ("conflict", "hide"))
        rows.extend(dict(fixed=True, event=event, cut="microphone", hold_ms=25)
                    for event in ("remove", "hide-unlinked"))
    else:
        rows = [dict(cut=cut, hold_ms=hold)
                for cut, hold in [(None, 0), *[(key, ms) for ms in (8, 25, 120) for key in ROUTES]]]
        if args.tails:
            rows.extend(dict(event="terminal", cut=route) for route in ROUTES)
    failures = 0
    for row in rows:
        if args.trace_fixed and (args.repeat or row.get("fixed")):
            row.update(fixed=True, trace_fixed=True)
        try:
            trial(args.binary.resolve(strict=True), row)
        except (ValueError, RuntimeError, sp.SubprocessError, KeyError) as error:
            row["error"] = type(error).__name__
            if row.get("stall") == "pressure" or row.get("event") == "pulses":
                row["reason"] = str(error)[:100]
            if (row["stage"] == "profile" or "seconds" in row or
                    row.get("event") in ("dual-repeat", "return-channel")) and isinstance(error, ValueError):
                row["reason"] = str(error)[:80]
            failures += 1
        finally:
            print("::notice::RELINK " + json.dumps(row, separators=(",", ":")), flush=True)
    if failures:
        raise SystemExit(f"{failures} probe trial(s) failed")
