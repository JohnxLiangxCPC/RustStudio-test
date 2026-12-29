"""Verify which PipeWire clock actually drives each isolated capture stream."""

from collections import Counter
from pathlib import Path
import re
import time

from worker_trace_pair import NODES, sample, worker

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
    for key, name in zip(INPUTS, NODES, strict=True):
        samples = [c for c in cycles if name in c["inputs"]]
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
