"""Contrast contiguous packet waits with same-input notification spacing."""
from collections import Counter
import re

from native_signals import adjacent
from pipewire_cycles import ticks

LIMIT = 32768


def parse(text, name):
    headers, pairs = [], []
    for line in text.splitlines():
        if line.startswith(f"{name} contiguous timing:"):
            match = re.fullmatch(rf"{name} contiguous timing: (\d+) retained, (\d+) unmatched, "
                                 r"(\d+) unavailable, (\d+) omitted", line)
            if not match:
                raise ValueError("invalid contiguous timing")
            headers.append(tuple(map(int, match.groups())))
        if not line.startswith(f"{name} contiguous waits:"):
            continue
        match = re.fullmatch(rf"{name} contiguous waits: cycle (\d+) step (\d+) ns((?: [0-9]+)+)", line)
        if not match or not headers:
            raise ValueError("invalid contiguous waits")
        cycle, frames = int(match[1]), int(match[2])
        values = list(map(int, match[3].split()))
        if (not 0 < frames <= cycle or cycle + (len(values)-1)*frames >= 2**64
                or len(values) > 128 or max(values) >= 2**64 or len(pairs) + len(values) > LIMIT):
            raise ValueError("invalid contiguous window")
        pairs.extend((cycle + i*frames, frames, ns) for i, ns in enumerate(values))
    (retained, unmatched, unavailable, omitted), = headers
    if retained != len(pairs) or omitted and retained != LIMIT:
        raise ValueError("incomplete contiguous waits")
    reached = sum(ns*48000 >= frames*10**9 for _, frames, ns in pairs)
    return dict(retained=retained, unmatched=unmatched, unavailable=unavailable,
                omitted=omitted, retained_reached=reached), pairs


def check_totals(summary, group):
    waits = group.get("runnable")
    total = sum(summary[k] for k in ("retained", "unmatched", "unavailable", "omitted"))
    if (not waits or total != group["pairs"] or summary["unavailable"] > waits["unavailable"]
            or summary["retained_reached"] > waits["reached"]
            or summary["retained"] - summary["retained_reached"] > waits["below"]
            or summary["unavailable"] + summary["unmatched"] < waits["unavailable"]):
        raise ValueError("contiguous waits disagree with packet counts")


def compare_waits(text, name, cycles, samples, spans):
    """The second comparison uses the following signal, not an extra packet wait."""
    result, pairs = parse(text, name)
    if not cycles:
        return result  # No per-cycle inference after a clock break.
    clock = [ticks(c["stamp"]) for c in cycles]
    index = {t: i for i, t in enumerate(clock)}
    if len(index) != len(clock):
        raise ValueError("ambiguous driver clock")
    counts = Counter(t for t, _, _ in pairs)
    excluded = dict(clock=0, duplicate=0, gap=0, counter=0, signal=0)
    result.update(eligible=0, nominal=0, excluded=excluded)
    for label in ("current", "following"):
        result[label] = dict(reached=0, below_nominal_reached=0, under_half=0, minimum_ns=None)
    for t, frames, wait in pairs:
        i = index.get(t)
        # Three signals require four clock stamps including the closing edge.
        if (i is None or i < 1 or i+2 >= len(clock)
                or any(cycles[j]["duration"] != frames or clock[j+1]-clock[j] != frames
                       for j in range(i-1, i+2))):
            excluded["clock"] += 1
            continue
        if counts[t] != 1:
            excluded["duplicate"] += 1
            continue
        if any(s is None or s[0] <= i+2 and i-1 <= s[1] for s in spans):
            excluded["gap"] += 1
            continue
        if any(samples[j][1] != "flat" for j in range(i-1, i+3)):
            excluded["counter"] += 1
            continue
        signals = adjacent(cycles, samples, [(i-1, i), (i, i+1)], {0, 1})
        if any(x[k] is None for x in signals for k in ("preceding", "returning")):
            excluded["signal"] += 1
            continue
        result["eligible"] += 1
        nominal = wait*48000 >= frames*10**9
        result["nominal"] += nominal
        for label, x in zip(("current", "following"), signals, strict=True):
            delta = x["returning"]["signal_ns"] - x["preceding"]["signal_ns"]
            bucket = result[label]
            bucket["minimum_ns"] = min(bucket["minimum_ns"] or delta, delta)
            bucket["under_half"] += delta*96000 < frames*10**9
            if wait >= delta:
                bucket["reached"] += 1
                bucket["below_nominal_reached"] += not nominal
                if not nominal and ("example" not in bucket or delta < bucket["example"]["input_ns"]):
                    bucket["example"] = dict(input_ns=delta, wait_ns=wait, frames=frames)
    return result
