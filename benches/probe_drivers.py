"""Verify which PipeWire clock actually drives each isolated capture stream."""

from collections import Counter
from contextlib import nullcontext
from pathlib import Path
import re
import time

from worker_trace_pair import NODES, REMOTE, sample, worker

INPUTS = ("system", "microphone")
DRIVERS = ("Dummy-Driver", "Second-Driver")


def configure(text, separate, quantum=None):
    if quantum is not None and (separate == "shared" or quantum not in (256, 1024)):
        raise ValueError("unexpected secondary period")
    if separate == "shared":
        return text
    if separate not in INPUTS:
        raise ValueError("unknown driver group")
    driver, = [line for line in text.splitlines() if "factory.name = support.node.driver" in line]
    second = driver.replace(DRIVERS[0], DRIVERS[1]).replace("pipewire.dummy", "pipewire.second")
    text = text.replace(driver, driver + "\n" + second)
    nodes = ("tone-mic",) if separate == "microphone" else ("tone-player", "test-output")
    for name in nodes:
        start = text.index("node.name = " + name + " ")
        end = text.index("node.param.PortConfig", start)
        part = text[start:end].replace("pipewire.dummy", "pipewire.second")
        if quantum is not None and name == nodes[0]:
            part = part.replace("node.driver = false", f"node.driver = false node.force-quantum = {quantum}")
        text = text[:start] + part + text[end:]
    return text


def packet_sizes(output, row):
    for key in INPUTS:
        sizes, = re.findall(rf"^{key} packet sizes: \d+ raw frames, \d+ rejected frames, "
                            r"min (\d+), max (\d+), (\d+) changes$", output, re.M)
        smallest, largest, changes = map(int, sizes)
        track = row[key]
        packets = track["packets"]
        if (not 0 < smallest <= largest or not 0 <= changes < packets
                or (changes == 0) != (smallest == largest)
                or not smallest * (packets - 1) + largest <= track["raw"] <= largest * (packets - 1) + smallest):
            raise ValueError("invalid observed packet sizes")
        track.update(min_frames=smallest, max_frames=largest, size_changes=changes)


def window(cli, row):
    time.sleep(.5)
    proc = Path(f"/proc/{cli.pid}")
    path = worker(proc)
    row["worker"] = None
    if not path:
        lower = time.monotonic_ns()
        time.sleep(3)
        return lower, time.monotonic_ns()
    with open(path, "rb", buffering=0) as handle:
        _, lower, first = sample(handle)
        time.sleep(3)
        upper, _, last = sample(handle)
    if worker(proc) != path or any(a > b for a, b in zip(first, last)):
        raise ValueError("worker changed or counters reset")
    cpu, wait, slices = (b-a for a, b in zip(first, last))
    row["worker"] = dict(cpu_ns=cpu, wait_ns=wait, slices=slices, span_ns=upper-lower)
    return lower, upper


def unsigned(item, key):
    value = item.get(key)
    if type(value) is not int or value < 0:
        raise ValueError("invalid profiler field " + key)
    return value


def verify(records, lower, upper, nodes, row):
    # Profiler records for distinct clocks can interleave. A new info
    # record ends the preceding cycle, even if its clock was out of range.
    cycles = []
    current = None
    for item in records:
        kind = item.get("type")
        if kind == "info":
            current = None
        elif kind == "clock":
            current = None
            stamp = unsigned(item, "nsec")
            if lower <= stamp <= upper:
                if item.get("rate") != "1/48000" or not unsigned(item, "duration"):
                    raise ValueError("unexpected clock format")
                current = dict(clock=unsigned(item, "id"), stamp=stamp, duration=item["duration"], inputs={})
                cycles.append(current)
        elif current is not None and kind == "driver":
            if "driver" in current or unsigned(item, "id") != current["clock"]:
                raise ValueError("inconsistent driver")
            current["driver"] = unsigned(item, "id")
        elif current is not None and kind == "follower" and item.get("name") in NODES:
            name = item["name"]
            if name in current["inputs"] or unsigned(item, "id") != nodes[name][0]:
                raise ValueError("ambiguous capture input")
            current["inputs"][name] = unsigned(item, "xrun_count")
    summary = row["drivers"] = {}
    observed_cycles = {}
    for key, name in zip(INPUTS, NODES, strict=True):
        samples = [c for c in cycles if name in c["inputs"]]
        observed_cycles[key] = samples
        ids = {c.get("driver") for c in samples}
        if len(ids) != 1 or None in ids or len(samples) < 2:
            raise ValueError("missing or changing driver")
        driver, = ids
        if samples != [c for c in cycles if c["clock"] == driver]:
            raise ValueError("missing capture follower")
        stamps = [c["stamp"] for c in samples]
        counts = [c["inputs"][name] for c in samples]
        if (any(a >= b for a, b in zip(stamps, stamps[1:]))
                or any(a > b for a, b in zip(counts, counts[1:]))):
            raise ValueError("nonmonotonic clock or xrun counter")
        if stamps[-1] - stamps[0] < (upper - lower) * 9 // 10:
            raise ValueError("short profiler window")
        # Round differences in scheduled nanoseconds once, in 48 kHz frames.
        steps = Counter(((b-a)*48000 + 500_000_000) // 1_000_000_000 for a, b in zip(stamps, stamps[1:]))
        step, matches = steps.most_common(1)[0]
        summary[key] = dict(step_frames=step, other_steps=len(stamps)-1-matches, driver=driver,
                            cycles=len(samples), span_ns=stamps[-1]-stamps[0],
                            quanta=sorted({c["duration"] for c in samples}), xruns=counts[-1]-counts[0])
    for key in INPUTS:
        target = DRIVERS[int(row["separate"] == key)]
        if summary[key]["driver"] != nodes[target][0]:
            raise ValueError("capture on unintended driver")
        if "quantum" in row:
            expected = row["quantum"] if key == row["separate"] else 512
            observed = summary[key]
            if (observed["quanta"] != [expected] or observed["step_frames"] != expected
                    or 2 * observed["other_steps"] >= observed["cycles"] - 1):
                raise ValueError("driver period differs from request")
    return observed_cycles


def switch_window(cli, run, row):
    """Change only the disposable server, with a stable interval between commands."""
    time.sleep(.45)
    proc = Path(f"/proc/{cli.pid}")
    path = worker(proc)
    periods = row["switch"]
    windows = []
    row["window_wait_ns"] = []
    with (open(path, "rb", buffering=0) if path else nullcontext()) as handle:
        def observe():
            if handle is not None:
                return sample(handle)
            now = time.monotonic_ns()
            return now, now, None

        def interval(start, end):
            a, b = start[2], end[2]
            if a is not None and any(x > y for x, y in zip(a, b, strict=True)):
                raise ValueError("worker counter reset during period change")
            row["window_wait_ns"].append(None if a is None else b[1] - a[1])

        for i, period in enumerate(periods):
            if i:
                # Zero releases the override, which should restore 512 frames.
                run("pw-metadata", "-r", REMOTE, "-n", "settings", "0", "clock.force-quantum",
                    str(0 if period == 512 else period))
                time.sleep(.20)
            start = observe()
            if i:
                interval(end, start)
            time.sleep(.85)
            end = observe()
            interval(start, end)
            windows.append((start[1], end[0]))
    if worker(proc) != path:
        raise ValueError("changed capture worker")
    return windows


def switch_summary(samples, name, windows, periods):
    """Tally steady and transition counter deltas without losing the crossing edges."""
    result = dict(cycles=[], switch_ns=[], steady_xruns=[], transition_xruns=[])
    previous = None
    for (low, high), period in zip(windows, periods, strict=True):
        phase = [c for c in samples if low <= c["stamp"] <= high]
        if (high <= low or len(phase) < 2 or phase[-1]["stamp"] - phase[0]["stamp"] < (high-low) * 9 // 10
                or any(c["duration"] != period for c in phase)):
            raise ValueError("unexpected or incomplete steady period")
        steps = [((b["stamp"] - a["stamp"]) * 48000 + 500_000_000) // 1_000_000_000
                 for a, b in zip(phase, phase[1:])]
        if 2 * steps.count(period) <= len(steps):
            raise ValueError("unexpected clock cadence during steady period")
        if previous is not None:
            if low <= last_high:
                raise ValueError("overlapping steady periods")
            result["transition_xruns"].append(phase[0]["inputs"][name] - previous["inputs"][name])
            if previous["duration"] == period:
                result["switch_ns"].append(None)
            else:
                first = next(c for c in samples if c["stamp"] > last_high and c["duration"] == period)
                result["switch_ns"].append(first["stamp"] - last_high)
        result["cycles"].append(len(phase))
        result["steady_xruns"].append(phase[-1]["inputs"][name] - phase[0]["inputs"][name])
        previous, last_high = phase[-1], high
    if (sum(result["steady_xruns"] + result["transition_xruns"])
            != samples[-1]["inputs"][name] - samples[0]["inputs"][name]):
        raise ValueError("unaccounted xrun increments")
    return result


def check_switch_packets(row):
    periods = row["switch"]
    changes = sum(a != b for a, b in zip(periods, periods[1:]))
    for name in INPUTS:
        track = row[name]
        if (track["min_frames"] != min(periods) or track["max_frames"] != max(periods)
                or track["size_changes"] < changes):
            raise ValueError("requested periods not reflected in actual packet sizes")
