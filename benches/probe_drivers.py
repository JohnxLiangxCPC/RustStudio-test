"""Verify which PipeWire clock actually drives each isolated capture stream."""

from collections import Counter
from contextlib import nullcontext
from pathlib import Path
import re
import time

from worker_trace_pair import NODES, REMOTE, sample, worker

INPUTS = ("system", "microphone")
DRIVERS = ("Dummy-Driver", "Second-Driver")


def configure(text, separate, quantum=None, *, primary_quantum=None):
    if primary_quantum is not None:
        if (separate not in INPUTS or any(type(n) is not int or n not in (256, 512)
                                          for n in (primary_quantum, quantum))):
            raise ValueError("invalid explicit driver periods")
        if "node.force-quantum" in text:
            raise ValueError("conflicting period override")
    elif quantum is not None and (separate == "shared" or quantum not in (256, 1024)):
        raise ValueError("unexpected secondary period")
    if separate == "shared":
        return text
    if separate not in INPUTS:
        raise ValueError("unknown driver group")
    driver, = [line for line in text.splitlines() if "factory.name = support.node.driver" in line]
    second = driver.replace(DRIVERS[0], DRIVERS[1]).replace("pipewire.dummy", "pipewire.second")
    text = text.replace(driver, driver + "\n" + second)
    nodes = ("tone-mic",) if separate == "microphone" else ("tone-player", "test-output")
    primary = "tone-player" if separate == "microphone" else "tone-mic"
    periods = {nodes[0]: quantum, primary: primary_quantum}
    for name in (*nodes, primary) if primary_quantum is not None else nodes:
        start = text.index("node.name = " + name + " ")
        end = text.index("node.param.PortConfig", start)
        part = text[start:end]
        if name in nodes:
            part = part.replace("pipewire.dummy", "pipewire.second")
        if (frames := periods.get(name)) is not None:
            if part.count("node.driver = false") != 1:
                raise ValueError("expected one private follower")
            part = part.replace("node.driver = false", f"node.driver = false node.force-quantum = {frames}")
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


class DriverClockError(ValueError):
    """Keep only relative evidence for the failed transition on this driver."""
    def __init__(self, message, stamps, observations, index):
        super().__init__(message)

        def step(a, b):
            return str(b-a) if all(type(x) is int and x >= 0 for x in (a, b)) else "?"

        def neighbor(i):
            if not 0 < i < len(stamps):
                return "?"
            return f"{stamps[i]-stamps[i-1]}/{step(observations[i-1][1], observations[i][1])}"

        left, right = observations[index-1:index+1]
        self.context = (f"position delta {step(left[1], right[1])}, cycle delta {step(left[2], right[2])}, "
                        f"neighbor ns/frames {neighbor(index-1)} {neighbor(index+1)}")


def verify(records, lower, upper, nodes, row, *, sequence=False, upstream=(), repeated=False,
           driver_counts=False, capture_wakes=False, driver_observations=False):
    upstream_ids = {nodes[name][0]: name for name in upstream}
    if len(upstream_ids) != len(upstream) or set(upstream).intersection(NODES):
        raise ValueError("ambiguous upstream selection")
    # Profiler records for distinct clocks can interleave. A new info
    # record ends the preceding cycle, even if its clock was out of range.
    observations = {}
    cycles = []
    current = info = None
    for item in records:
        kind = item.get("type")
        if kind == "info":
            current = None
            info = item
        elif kind == "clock":
            current = None
            header, info = info, None
            stamp = unsigned(item, "nsec")
            if lower <= stamp <= upper:
                if item.get("rate") != "1/48000" or not unsigned(item, "duration"):
                    raise ValueError("unexpected clock format")
                current = dict(clock=unsigned(item, "id"), stamp=stamp, duration=item["duration"], inputs={})
                if driver_observations:
                    current["cycle"] = item.get("cycle")
                    current["flags"] = item.get("flags")
                if capture_wakes:
                    current["followers"] = {}
                if sequence:
                    current["sequence"] = unsigned(header or {}, "count")
                observations.setdefault(current["clock"], []).append(
                    ((header or {}).get("count"), item.get("position"), item.get("cycle")))
                cycles.append(current)
        elif current is not None and kind == "driver":
            if "driver" in current or unsigned(item, "id") != current["clock"]:
                raise ValueError("inconsistent driver")
            current["driver"] = unsigned(item, "id")
            if driver_observations:
                current["driver_observation"] = item
            if driver_counts and "xrun_count" in item:
                current["driver_xruns"] = unsigned(item, "xrun_count")
        elif current is not None and kind == "follower" and item.get("name") in NODES:
            name = item["name"]
            if name in current["inputs"] or unsigned(item, "id") != nodes[name][0]:
                raise ValueError("ambiguous capture input")
            current["inputs"][name] = unsigned(item, "xrun_count")
            if capture_wakes:
                current["followers"][name] = item
        elif current is not None and kind == "follower" and upstream_ids:
            name = item.get("name")
            if name in upstream or item.get("id") in upstream_ids:
                if (name not in upstream or unsigned(item, "id") != nodes[name][0]
                        or name in current["inputs"]):
                    raise ValueError("ambiguous upstream follower")
                current["inputs"][name] = unsigned(item, "xrun_count")
    summary = row["drivers"] = {}
    observed_cycles = {}
    for key, name in zip(INPUTS, NODES, strict=True):
        samples = [c for c in cycles if name in c["inputs"]]
        ids = {c.get("driver") for c in samples}
        if len(ids) != 1 or None in ids or len(samples) < 2:
            raise ValueError("missing or changing driver")
        driver, = ids
        ticks = [c for c in cycles if c["clock"] == driver]
        observed_cycles[key] = ticks
        if "switch" not in row and samples != ticks:
            raise ValueError("missing capture follower")
        if any(c.get("driver") != driver for c in ticks):
            raise ValueError("incomplete driver record")
        stamps = [c["stamp"] for c in ticks]
        counts = [c["inputs"][name] for c in samples]
        # A follower can disappear during switching, so its sample index
        # need not be the clock cycle index. Never publish absolute stamps.
        for index, (before, after) in enumerate(zip(stamps, stamps[1:]), 1):
            if after == before and repeated and sequence:
                # A repeated scheduled time can have a different counter.
                # Keep both observations and require distinct sequence numbers.
                if ticks[index]["sequence"] <= ticks[index-1]["sequence"]:
                    raise ValueError("repeated timestamp without advancing profiler sequence")
                continue
            if after <= before:
                kind = "duplicate" if after == before else "backward"
                # A repeated scheduled time alone cannot distinguish a repeated
                # profiler sample from a new cycle with the same timestamp.
                a, b = (entry[0] for entry in observations[driver][index-1:index+1])
                advance = b-a if all(type(n) is int and n >= 0 for n in (a, b)) else "unknown"
                left, right = (tick["inputs"] for tick in ticks[index-1:index+1])
                rises = [str(right[n]-left[n]) if n in left and n in right else "?" for n in NODES]
                # A missing delta cannot say whether this is startup, teardown
                # or a gap within the observed follower lifetime. Check only
                # this clock, in profiler order, including both edge readings.
                def visibility(node):
                    prior = any(node in ticks[i]["inputs"] for i in range(index - 1))
                    later = any(node in ticks[i]["inputs"] for i in range(index + 1, len(ticks)))
                    return "".join("1" if seen else "0" for seen in (prior, node in left, node in right, later))

                seen = "/".join(visibility(n) for n in NODES)
                raise DriverClockError(
                    f"{key} {kind} driver clock at cycle {index}, delta {after-before} ns, "
                    f"sequence delta {advance}, xrun deltas {'/'.join(rises)}, followers {seen}",
                    stamps, observations[driver], index)
        for index, (before, after) in enumerate(zip(counts, counts[1:]), 1):
            if after < before:
                raise ValueError(f"{key} xrun counter decreased at follower sample {index}, delta {after-before}")
        if stamps[-1] - stamps[0] < (upper - lower) * 9 // 10:
            raise ValueError("short profiler window")
        # Round differences in scheduled nanoseconds once, in 48 kHz frames.
        steps = Counter(((b-a)*48000 + 500_000_000) // 1_000_000_000 for a, b in zip(stamps, stamps[1:]))
        step, matches = steps.most_common(1)[0]
        summary[key] = dict(step_frames=step, other_steps=len(stamps)-1-matches, driver=driver,
                            cycles=len(ticks), span_ns=stamps[-1]-stamps[0],
                            quanta=sorted({c["duration"] for c in ticks}), xruns=counts[-1]-counts[0])
    for key in INPUTS:
        target = DRIVERS[int(row["separate"] == key)]
        if summary[key]["driver"] != nodes[target][0]:
            raise ValueError("capture on unintended driver")
        if "quantum" in row:
            expected = row["quantum"] if key == row["separate"] else row.get("primary_quantum", 512)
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
            # Sweep the second command across roughly one 1024-frame period.
            # Record the actual preceding clock phase separately from this request.
            extra = row.get("extra_ms", 0) if i == 1 else 0
            time.sleep(.85 + extra / 1000)
            end = observe()
            interval(start, end)
            windows.append((start[1], end[0]))
    if worker(proc) != path:
        raise ValueError("changed capture worker")
    return windows


def switch_summary(samples, name, windows, periods):
    """Tally steady and transition counter deltas without losing the crossing edges."""
    result = dict(cycles=[], before_ns=[], switch_ns=[], steady_xruns=[], transition_xruns=[], absent=[])
    previous = None
    for (low, high), period in zip(windows, periods, strict=True):
        phase = [c for c in samples if low <= c["stamp"] <= high]
        if (high <= low or len(phase) < 2 or phase[-1]["stamp"] - phase[0]["stamp"] < (high-low) * 9 // 10
                or any(c["duration"] != period for c in phase)):
            raise ValueError("unexpected or incomplete steady period")
        if any(name not in c["inputs"] for c in phase):
            raise ValueError("missing steady capture follower")
        steps = [((b["stamp"] - a["stamp"]) * 48000 + 500_000_000) // 1_000_000_000
                 for a, b in zip(phase, phase[1:])]
        if 2 * steps.count(period) <= len(steps):
            raise ValueError("unexpected clock cadence during steady period")
        if previous is not None:
            if low <= last_high:
                raise ValueError("overlapping steady periods")
            # A graph reconfiguration can leave driver cycles with no follower.
            # Only two observed counters can bound the whole transition.
            absent = sum(name not in c["inputs"] for c in samples if last_high < c["stamp"] < low)
            if absent and previous["duration"] == period:
                raise ValueError("missing capture follower without period change")
            result["absent"].append(absent)
            result["before_ns"].append(last_high - previous["stamp"])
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
        if (track["min_frames"] > min(periods) or track["max_frames"] < max(periods)
                or track["size_changes"] < changes):
            raise ValueError("requested periods not reflected in actual packet sizes")


def check_packet_order(output, row, observed):
    """Reconstruct all raw frames, including packets rejected later by the mixer."""
    expected = [(a, b) for a, b in zip(row["switch"], row["switch"][1:]) if a != b]
    for name in INPUTS:
        track = row[name]
        header, = re.findall(rf"^{name} size changes: (\d+) retained, (\d+) omitted$", output, re.M)
        changes = re.findall(rf"^{name} size change: packet (\d+) starts (-?\d+), (\d+) to (\d+) frames, "
                             r"offset (-?\d+), cycle (\d+), wait (unknown|\d+ ns)$", output, re.M)
        if tuple(map(int, header)) != (len(changes), 0) or len(changes) != track["size_changes"]:
            raise ValueError("incomplete packet size trace")
        previous = total = 0
        length = int(changes[0][2]) if changes else row["switch"][0]
        lengths = [length]
        track["initial_frames"] = length
        details = track["boundaries"] = []
        pairs = []
        samples = observed[name]
        edges = [b for a, b in zip(samples, samples[1:]) if a["duration"] != b["duration"]]
        first_cycle = (samples[0]["stamp"] * 48000 + 500_000_000) // 1_000_000_000
        for change in changes:
            packet, start, before, after, offset, cycle = map(int, change[:-1])
            if not previous < packet < track["packets"] or length != before or before == after:
                raise ValueError("invalid packet size chain")
            total += (packet - previous) * before
            previous, length = packet, after
            lengths.append(after)
            i = len(pairs)
            # Express the clock difference in sample frames, never publish absolute timestamps.
            lag = None
            startup = cycle < first_cycle
            if startup and pairs:
                raise ValueError("packet cycle returned to startup")
            if not startup:
                pairs.append((before, after))
            if not startup and i < len(edges) and edges[i]["duration"] == after:
                lag = cycle - (edges[i]["stamp"] * 48000 + 500_000_000) // 1_000_000_000
            details.append(dict(packet=packet, start=start, size=after, offset=offset, cycle_delta=lag,
                                wait_ns=None if change[-1] == "unknown" else int(change[-1].split()[0])))
            if startup:
                details[-1]["startup"] = True
        if min(lengths) != track["min_frames"] or max(lengths) != track["max_frames"]:
            raise ValueError("packet length extremes disagree")
        if total + (track["packets"] - previous) * length != track["raw"]:
            raise ValueError("packet size trace differs from raw length")
        if (pairs != expected or length != row["switch"][-1]
                or [c["duration"] for c in edges] != [b for _, b in expected]):
            raise ValueError("unexpected packet or clock period order")


def join_switch_gaps(output, row, observed):
    """Use each stream's own clock, keeping absent and ambiguous counters unknown."""
    from stall_profile import local_edges, shared_frames
    mixed = shared_frames(output, row["expected"])
    small = []
    for name, node in zip(INPUTS, NODES, strict=True):
        track = row[name]
        ticks = {}
        for sample in observed[name]:
            tick = (sample["stamp"] * 48000 + 500_000_000) // 1_000_000_000
            ticks[tick] = None if tick in ticks else sample["inputs"].get(node)
        edges, counts = local_edges(output, name, track["jumps"], ticks, mixed, row["expected"])
        packets = re.findall(rf"^{name} gap native: (\d+) packet (\d+) driver ", output, re.M)
        changes = {entry["packet"]: entry for entry in track["boundaries"]}
        previous = 0
        for i, (edge, pair) in enumerate(zip(edges, packets, strict=True)):
            index, packet = map(int, pair)
            if i != index or not previous < packet < track["packets"]:
                raise ValueError("invalid gap packet order")
            previous = packet
            edge["packet"] = packet
            boundary = changes.pop(packet, None)
            edge["changed"] = boundary is not None
            if boundary and (boundary["start"] != edge["start"] + edge["frames"]
                             or boundary["offset"] != edge["frames"]
                             or boundary["wait_ns"] != edge["wait_ns"]):
                raise ValueError("gap and size change traces disagree")
        # TIMESTAMP_TOLERANCE is two milliseconds at 48 kHz.
        if any(change["offset"] > 96 for change in changes.values()):
            raise ValueError("missing gap at size change")
        spans, matched, ambiguous = small_offsets(mixed, edges, changes.values())
        rest = counts["unmatched"] - len(matched) - ambiguous
        if rest < 0:
            raise ValueError("inconsistent shared frame coverage")
        small.append(matched)
        track.update(edges=edges, shared_by_xrun=counts, small_offsets=spans,
                     ambiguous_small=ambiguous, unexplained=rest)
    row["shared_small"] = len(small[0] & small[1])


def small_offsets(mixed, edges, changes):
    """Partition only the shared positions outside all traced forward jumps."""
    owners = {}
    for change in changes:
        if not 0 < change["offset"] <= 96:
            continue
        end = change["start"]
        for frame in range(end - change["offset"], end):
            if frame not in mixed or any(e["start"] <= frame < e["start"] + e["frames"] for e in edges):
                continue
            owners[frame] = None if frame in owners else change["packet"]
    spans = []
    matched = set()
    for frame, packet in sorted(owners.items()):
        if packet is None:
            continue
        matched.add(frame)
        if spans and spans[-1]["packet"] == packet and spans[-1]["end"] == frame:
            spans[-1]["end"] += 1
        else:
            spans.append(dict(packet=packet, start=frame, end=frame+1))
    return spans, matched, len(owners) - len(matched)


def check_size_advice(output, diagnostics, row):
    for key, label in zip(INPUTS, ("System audio", "Microphone"), strict=True):
        track = row[key]
        skips = [b["corrected"] for b in track["boundaries"] if b["marked"] and b["clock"] == "reset"
                 and b["corrected"] is not None and 0 < b["corrected"] <= 96]
        prefix = f"{label} marked packet length changes with short clock skips"
        lines = [line for line in diagnostics.splitlines() if line.startswith(prefix)]
        expected = []
        if skips and track["missing"]:
            expected.append(f"{prefix}: events {len(skips)}, corrected frames {sum(skips)}. "
                            "Check PipeWire graph changes.")
        if prefix in output or lines != expected:
            raise ValueError("incorrect marked clock skip advice")
        prefix = f"{label} packet length changed"
        lines = [line for line in diagnostics.splitlines() if line.startswith(prefix)]
        matched = sum(edge["changed"] for edge in track["edges"])
        expected = []
        if matched and track["missing"]:
            expected.append(f"{prefix} at {matched} of {track['jumps']} timestamp gaps. "
                            "Compare with a fixed PipeWire period.")
        if prefix in output or lines != expected:
            raise ValueError("incorrect period change advice")


def size_clocks(output, row):
    for name in INPUTS:
        records = re.findall(rf"^{name} size clock: packet (\d+) (reset|continuous|rejected), "
                             r"marked (true|false), corrected offset (unknown|-?\d+)$", output, re.M)
        track = row[name]
        for boundary, values in zip(track["boundaries"], records, strict=True):
            packet, state, flag, offset = values
            marked = flag == "true"
            corrected = None if offset == "unknown" else int(offset)
            if int(packet) != boundary["packet"] or (state == "rejected" and not track["rejected"]):
                raise ValueError("inconsistent clock decision at length transition")
            if state == "continuous" and (marked or corrected is None or abs(corrected) > 96):
                raise ValueError("invalid continuous clock at length transition")
            boundary.update(clock=state, marked=marked, corrected=corrected)
