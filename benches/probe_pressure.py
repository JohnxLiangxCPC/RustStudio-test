"""Profile two continuously linked synthetic inputs under controlled encoder load."""
from collections import Counter
import os
from pathlib import Path
import re
import subprocess as sp
import tempfile

from pipewire_cycles import ticks
from probe_drivers import verify
from stall_profile import local_edges, shared_frames
from worker_trace_pair import frame_count, latency_trials, observe, placement, stop, wait_for, worker


def cases():
    block = [("idle", 0), ("separate", 0), ("shared", 0), ("shared", 19)]
    return [dict(stall="pressure", fixed=True, trace_fixed=True, cut=None,
                 mode=mode, worker_nice=nice, attempt=i)
            for i, (mode, nice) in enumerate(block + block[::-1], 1)]


def periods():
    return [dict(stall="pressure", fixed=True, trace_fixed=True, cut=None, mode="shared",
                 worker_nice=nice, capture_frames=frames, attempt=i)
            for i, (frames, nice) in enumerate(latency_trials(), 1)]


def prepare(row, stack, root):
    mode = row["mode"]
    allowed = os.sched_getaffinity(0)
    block = row.get("placement_block_size", 6 if "capture_frames" in row else 4)
    cpus = placement(allowed, "shared" if mode == "idle" else mode, row["attempt"], block_size=block)
    if "placement_block_size" in row:
        pair = sorted(allowed)[:2]
        row["worker_slot"] = pair.index(cpus[0])
        row["encoder_slot"] = None if mode == "idle" else pair.index(cpus[1])
    prefix = ["taskset", "-c", str(cpus[1])]
    if "encoder_nice" in row:
        target = row["encoder_nice"]
        if (mode != "shared" or row.get("worker_nice") != 0 or type(target) is not int
                or target not in (0, 10, 19) or os.getpriority(os.PRIO_PROCESS, 0) != 0):
            raise ValueError("invalid encoder priority comparison")
        # Lower only this child before FFmpeg creates any threads.
        prefix.extend(["nice", "-n", str(target)])
    if mode == "idle":
        return cpus, None, None
    progress = stack.enter_context(tempfile.TemporaryFile())
    encoder = sp.Popen([*prefix, "ffmpeg", "-nostdin", "-loglevel", "error",
                        "-nostats", "-stats_period", "0.1", "-progress", "pipe:1", "-re", "-f", "lavfi",
                        "-i", "testsrc2=size=1920x1080:rate=60", "-an", "-c:v", "libx264",
                        "-preset", "veryfast", "-threads", "4", "-bf", "0", "-tune", "zerolatency",
                        "-f", "null", "-"], cwd=root, stdout=progress, stderr=sp.DEVNULL)
    stack.callback(stop, encoder)
    wait_for(encoder, lambda: frame_count(progress) >= 6)
    return cpus, progress, encoder


def measure(cli, row, load):
    cpus, progress, encoder = load
    if encoder is None:
        proc = Path("/proc") / str(cli.pid)
        path = wait_for(cli, lambda: worker(proc))
        tid = int(Path(path).parent.name)
        target = row.get("worker_nice", 0)
        if (target not in (0, 19) or tid == cli.pid or Path(path).parent.parent != proc / "task"
                or cli.poll() is not None or os.sched_getaffinity(tid) != os.sched_getaffinity(0)
                or os.getpriority(os.PRIO_PROCESS, tid) != 0 or os.sched_getscheduler(tid) != os.SCHED_OTHER):
            raise ValueError("unexpected idle worker")
        os.sched_setaffinity(tid, {cpus[0]})
        if target:
            os.setpriority(os.PRIO_PROCESS, tid, target)
        if worker(proc) != path or os.getpriority(os.PRIO_PROCESS, tid) != target:
            raise ValueError("idle capture priority not applied")
    lower, upper, row["worker"] = observe(cli, row, progress, encoder, cpus if encoder else None)
    if encoder is None and (worker(proc) != path or os.sched_getaffinity(tid) != {cpus[0]}
                            or os.getpriority(os.PRIO_PROCESS, tid) != target
                            or os.sched_getscheduler(tid) != os.SCHED_OTHER):
        raise ValueError("idle worker changed")
    return lower, upper


def locate_gap(edges, position):
    """Compare relative mixer and raw positions. Resets can produce overlapping jumps."""
    indexes = [i for i, edge in enumerate(edges)
               if edge["start"] <= position < edge["start"] + edge["frames"]]
    if len(indexes) != 1:
        return dict(status="ambiguous" if indexes else "unmatched")
    index, = indexes
    edge = edges[index]
    wait = edge["wait_ns"]
    prior = edge["prior_frames"]
    return dict(status="unique", index=index, offset=position-edge["start"], frames=edge["frames"],
                prior_frames=prior, wait_ns=wait, xrun_delta=edge["xrun_delta"],
                waited_period=None if wait is None else wait*48000 >= prior*1_000_000_000)


def attach_boundaries(boundaries, edges, stamps, pairs, declarations, follower):
    """Attach per-jump counters and, only on a verified timeline, one driver cycle."""
    for point in boundaries.values():
        gap = point["gap"] = locate_gap(edges, point["missing"])
        if gap["status"] != "unique":
            continue
        i = gap["index"]
        edge = edges[i]
        declaration = declarations[i]
        offset = gap["offset"]
        gap["declared_empty"] = None
        if declaration["status"] == "none":
            gap["declared_empty"] = False
        elif declaration["status"] == "positioned":
            start = declaration["offset"]
            gap["declared_empty"] = start <= offset < start + declaration["frames"]
        gap["aligned"] = edge.get("aligned")
        if not gap["aligned"]:
            continue
        before, after = map(int, pairs[i])
        first = before + gap["prior_frames"]
        target = first + offset
        # match_cycles validated consecutive steps. Use actual durations
        # because the driver can change period within an interval.
        candidates = [(t, tick) for t, tick in stamps.items()
                      if first <= t <= target < t+tick["duration"] <= after]
        if len(candidates) != 1:
            raise ValueError("incomplete pulse boundary cycle")
        (t, tick), = candidates
        gap["cycle"] = dict(start=t-first, frames=tick["duration"],
                            visible=follower in tick["inputs"])


def pressure_edges(output, name, track, cycles, mixed, *, boundaries=None, links=None, retain_native=False):
    # Avoid importing probe_relink twice while its command line is starting.
    from pipewire_retry_recording import FOLLOWER, gap_coverage, match_cycles, native_span
    from probe_relink import trace_intervals

    stamps = {ticks(c["stamp"]): c for c in cycles}
    if len(stamps) != len(cycles):
        raise ValueError("ambiguous pressure clock")
    counts = {t: c["inputs"].get(FOLLOWER[name]) for t, c in stamps.items()}
    owners = {}
    edges, shared = local_edges(output, name, track["jumps"], counts, mixed, owners=owners)
    pairs = re.findall(rf"^{name} gap cycles: (\d+) to (\d+), missing \d+ input frames$", output, re.M)
    drivers = re.findall(rf"^{name} gap native: (\d+) packet \d+ driver (unknown|\d+),", output, re.M)
    _, intervals = trace_intervals(output, name, track["jumps"])
    declarations = []
    for i, (edge, pair, native, interval) in enumerate(zip(edges, pairs, drivers, intervals, strict=True)):
        before, after = map(int, pair)
        if int(native[0]) != i:
            raise ValueError("misordered pressure gap")
        driver = None if native[1] == "unknown" else int(native[1])
        raw = dict(driver=driver, frames=edge["frames"], prior=interval[0],
                   timestamp=interval[0]+edge["frames"])
        empty = native_span(output, i, raw, name)["empty"]
        declarations.append(empty)
        edge["empty"] = empty["status"]
        if retain_native:
            edge["driver_step"] = driver
            if empty["status"] == "positioned":
                edge["empty_span"] = empty
        edge["prior_frames"] = interval[0]
        if before not in stamps or after not in stamps or before >= after:
            edge["window"] = "unmatched"
            continue
        bracket = match_cycles(cycles, before, after, name)
        if bracket["xruns"] != edge["xrun_delta"]:
            raise ValueError("conflicting pressure counters")
        aligned = (raw["timestamp"] == driver == after-before and stamps[before]["duration"] == interval[0])
        edge.update(window="matched", aligned=aligned, absent=bracket["absent_frames"],
                    visible=len(bracket["visible"]),
                    coverage=gap_coverage(cycles, before, after, raw, name, empty))
    if links is not None:
        links[name] = (owners, pairs, edges)
    if boundaries:
        attach_boundaries(boundaries, edges, stamps, pairs, declarations, FOLLOWER[name])
    return edges, shared


def pressure_totals(edges):
    """Count raw forward jumps, including repeats after resets, never unique mixer positions."""
    totals = {}
    for edge in edges:
        delta = edge["xrun_delta"]
        kind = "unknown" if delta is None else "rise" if delta else "flat"
        group = totals.setdefault(kind, dict(gaps=0, frames=0, unaligned=0, absent=0,
                                             visible_plain=0, visible_declared=0, visible_uncertain=0,
                                             waits=0, long_waits=0))
        group["gaps"] += 1
        frames = edge["frames"]
        group["frames"] += frames
        wait = edge["wait_ns"]
        if wait is not None:
            group["waits"] += 1
            group["long_waits"] += int(wait*48000 >= edge["prior_frames"]*1_000_000_000)
        if not edge.get("aligned"):
            group["unaligned"] += frames
            continue
        absent = edge["absent"]
        if not 0 <= absent <= frames:
            raise ValueError("capture absence exceeds raw gap")
        group["absent"] += absent
        visible = frames-absent
        if edge["empty"] == "none":
            group["visible_plain"] += visible
        elif edge["empty"] == "positioned":
            coverage = edge["coverage"]
            if coverage["visible_empty"] + coverage["visible"] != visible:
                raise ValueError("conflicting visible cycle totals")
            group["visible_declared"] += coverage["visible_empty"]
            group["visible_plain"] += coverage["visible"]
        else:
            group["visible_uncertain"] += visible
    return totals


def joint_loss(mixed, links):
    """Count each lost mix frame once, preserving independent endpoint readings."""
    left, right = (links[k] for k in ("system", "microphone"))
    assignments = Counter((left[0].get(pos, -1), right[0].get(pos, -1)) for pos in mixed)
    totals = dict(ambiguous=0, unmatched=0, unaligned=0, different_cycles=0, paired=0)
    groups = Counter()

    def evidence(edge):
        delta, wait = edge["xrun_delta"], edge["wait_ns"]
        xrun = "unknown" if delta is None else "rise" if delta else "flat"
        if wait is None:
            return xrun, "unknown"
        if not wait:
            return xrun, "zero"
        long = wait*48000 >= edge["prior_frames"]*1_000_000_000
        return xrun, "long" if long else "short"

    for (i, j), count in assignments.items():
        if i is None or j is None:
            totals["ambiguous"] += count
        elif i < 0 or j < 0:
            totals["unmatched"] += count
        else:
            a, b = left[2][i], right[2][j]
            if not (a.get("aligned") and b.get("aligned")):
                totals["unaligned"] += count
            elif left[1][i] != right[1][j]:
                totals["different_cycles"] += count
            else:
                totals["paired"] += count
                groups[evidence(a), evidence(b)] += count
    if sum(totals.values()) != len(mixed) or sum(groups.values()) != totals["paired"]:
        raise ValueError("inconsistent shared scheduling totals")
    # Never serialize the absolute PipeWire clocks or add the worker waits.
    totals["groups"] = [dict(xruns=[a[0], b[0]], waits=[a[1], b[1]], frames=n)
                        for (a, b), n in sorted(groups.items())]
    return totals


def compare_windows(inner, outer):
    """Keep the worker sample as the reference, and count newly covered gaps."""
    extra = dict(new_intervals=0, outside=0, mismatched=0)
    for old, new in zip(inner, outer, strict=True):
        if any(old[k] != new[k] for k in ("start", "frames", "prior_frames", "wait_ns", "shared")):
            raise ValueError("changed raw gap between profiler windows")
        if old["window"] == "matched":
            if old != new:
                raise ValueError("conflicting profiler observations inside the worker sample")
        elif new["window"] == "matched":
            extra["new_intervals"] += 1
        if new["window"] == "unmatched":
            extra["outside"] += new["shared"]
        elif not new["aligned"]:
            extra["mismatched"] += new["shared"]
    return extra


def counter_timeline(cycles, follower, pairs, edges, total):
    """Locate observed increases on the driver clock, never on the mixer clock."""
    index = {ticks(c["stamp"]): i for i, c in enumerate(cycles)}
    if len(index) != len(cycles):
        raise ValueError("ambiguous counter clock")
    # Each pair covers transitions (left, right], including the first delivered
    # packet after the gap. Do not charge the shared endpoint to a second gap.
    spans = []
    for pair, edge in zip(pairs, edges, strict=True):
        left, right = (index.get(int(t)) for t in pair)
        if edge["window"] == "unmatched":
            spans.append(None)
        elif left is None or right is None or left >= right:
            raise ValueError("invalid matched counter interval")
        else:
            spans.append([left, right])

    changes = []
    previous = None
    for i, c in enumerate(cycles):
        value = c["inputs"].get(follower)
        if value is None:
            continue
        if previous is not None:
            j, old = previous
            if value < old:
                raise ValueError("counter reset inside profile")
            if value > old:
                step = ticks(c["stamp"]) - ticks(cycles[j]["stamp"])
                adjacent = i == j+1 and step == cycles[j]["duration"]
                # A rise across missing observations has a known magnitude
                # but no unique cycle. Preserve both bounds without attribution.
                owners = ([k for k, span in enumerate(spans) if span and span[0] < i <= span[1]]
                          if adjacent else None)
                changes.append(dict(start=j, end=i, frames=step, delta=value-old, gaps=owners))
        previous = i, value
    if sum(change["delta"] for change in changes) != total:
        raise ValueError("inconsistent profile xrun total")
    return dict(spans=spans, changes=changes)


def xrun_intervals(cycles, changes, lower, upper, worker_total, probe_total):
    """Partition observed rises by both driver timestamps. Leave boundary rises separate."""
    if not lower < upper:
        raise ValueError("invalid worker interval")
    groups = {key: dict(xruns=0, unpaired=0) for key in ("before", "entry", "worker", "exit", "after")}
    for change in changes:
        start = cycles[change["start"]]["stamp"]
        end = cycles[change["end"]]["stamp"]
        if end < lower:
            key = "before"
        elif start > upper:
            key = "after"
        elif start < lower:
            # The verified worker sample must have at least two visible readings.
            if end > upper:
                raise ValueError("counter change spans entire worker interval")
            key = "entry"
        elif end > upper:
            key = "exit"
        else:
            key = "worker"
        groups[key]["xruns"] += change["delta"]
        if change["gaps"] is None:
            groups[key]["unpaired"] += change["delta"]
    if (groups["worker"]["xruns"] != worker_total
            or sum(group["xruns"] for group in groups.values()) != probe_total):
        raise ValueError("xrun intervals disagree with observed increments")
    return groups


def extended_pressure(output, row, records, start, end, nodes, mixed, *, edge_output=None, worker_window=None):
    """Re-read the same profile from process launch through exit, without extrapolation."""
    from pipewire_retry_recording import FOLLOWER

    options = dict(separate="shared", switch=True)
    cycles = verify(records, start, end, nodes, options)
    extended = dict(span_ns=end-start, profiles=options["drivers"])
    links = {}
    for name, observations in cycles.items():
        track = row[name]
        # Copy only the detector input positions. The narrow-window
        # observations must remain intact, even on the same raw gap.
        points = {k: dict(missing=v["missing"]) for k, v in row.get("boundaries", {}).get(name, {}).items()}
        edges, _ = pressure_edges(output, name, track, observations, mixed, boundaries=points, links=links)
        extended[name] = compare_windows(track["edges"], edges)
        extended[name]["counter_timeline"] = counter_timeline(
            observations, FOLLOWER[name], links[name][1], edges, options["drivers"][name]["xruns"])
        if worker_window is not None:
            extended[name]["xrun_intervals"] = xrun_intervals(
                observations, extended[name]["counter_timeline"]["changes"], *worker_window,
                track["profile"]["xruns"], options["drivers"][name]["xruns"])
        if edge_output is not None:
            edge_output[name] = edges
        if points:
            extended[name]["boundaries"] = points
    extended["shared_scheduling"] = joint_loss(mixed, links)
    return extended


def trace_limits(output, limit=144000):
    """Keep validated totals when one of the three interval histories filled."""
    from audio_gaps import shared_gap, shared_trace

    headers = re.findall(r"^(?:Shared mix|system gap|microphone gap) trace: \d+ intervals, "
                         r"(\d+) omitted$", output, re.M)
    if not any(map(int, headers)):
        return None
    both, = re.findall(r"^Both inputs missing: (\d+) stereo frames$", output, re.M)
    both = int(both)
    shared = shared_trace(output, both, limit, shared_gap(output, both, limit))
    if shared is None or len(headers) != 3:
        raise ValueError("missing bounded pressure trace")
    result = dict(shared=dict(retained=len(shared["intervals"]), omitted=shared["omitted"],
                              omitted_frames=shared["omitted_frames"], frames=both))
    for name in ("system", "microphone"):
        count, = re.findall(rf"^{name} input: \d+ packets, forward gaps (\d+),", output, re.M)
        header, = re.findall(rf"^{name} gap trace: (.*)$", output, re.M)
        retained, omitted = min(64, int(count)), max(0, int(count) - 64)
        positions = re.findall(rf"^{name} gap position: (.*)$", output, re.M)
        if (header != f"{retained} intervals, {omitted} omitted" or len(positions) != retained
                or any(not re.fullmatch(rf"{i} starts -?\d+ for [1-9]\d* frames", line)
                       for i, line in enumerate(positions))):
            raise ValueError(f"inconsistent bounded {name} gap trace")
        counts, = re.findall(rf"^{name} missing frames: expired (\d+), holes (\d+), underrun (\d+)$",
                             output, re.M)
        result[name] = dict(retained=retained, omitted=omitted, missing=sum(map(int, counts)))
    a, b = (result[name]["missing"] for name in ("system", "microphone"))
    if not both <= min(a, b) or a + b - both > limit:
        raise ValueError("inconsistent bounded mix loss")
    return result


def limited_pulse_counts(output, limits, exit_code):
    """Retain measured seconds even when timestamp jumps cannot be assigned to frames."""
    from audio_gaps import mix_losses, shared_gap, shared_trace
    from mix_buckets import RATE, loss_buckets, per_second_rows, second_counts

    rejected = exit_code == 1
    if exit_code not in (0, 1) or re.search(
            r"^(?:Pulse second|Pulse pair|Pulse mix age|Input pulses)" if rejected else r"^Rejected pulse",
            output, re.M):
        raise ValueError("conflicting pulse reports after trace overflow")
    seconds = 3
    total = seconds * RATE
    prefix = "Rejected pulse second" if rejected else "Pulse second"
    rows, shared = per_second_rows(output, prefix, seconds, markers=rejected)
    if shared is None:
        raise ValueError("missing measured intersections after trace overflow")
    counts = dict(trace="rejected" if rejected else "regular")
    if rejected:
        # Independent detections cannot establish an offset between the two inputs.
        markers = [(left, right) for _, left, _, right in rows]
        if any(max(pair) > min((RATE+671)//672, (total-i*RATE)//672) for i, pair in enumerate(markers)):
            raise ValueError("too many detected markers")
        counts["markers_by_second"] = [dict(system=a, microphone=b) for a, b in markers]
        rows = [(a, b) for a, _, b, _ in rows]

    names = ("system", "microphone")
    both = limits["shared"]["frames"]
    peak = shared_gap(output, both, total)
    trace = shared_trace(output, both, total, peak)
    inputs = {}
    for name in names:
        missing = limits[name]["missing"]
        aligned = re.findall(rf"^{name}: (\d+)/(\d+) aligned frames, missing (\d+)(?:,|$)", output, re.M)
        if len(aligned) != 1 or tuple(map(int, aligned[0])) != (total-missing, total, missing):
            raise ValueError("pulse pressure totals disagree with aligned frames")
        inputs[name] = dict(missing=missing)
    losses = mix_losses(output, inputs, both, total, check_longest=False, shared=peak, allow_unclassified=True)
    for name in names:
        if losses:
            inputs[name]["mix_losses"] = losses[name]
    result = dict(inputs, mixed_frames=total, both_missing=both, longest_shared_gap=peak)
    counts["missing_by_second"] = loss_buckets(result, rows, shared)
    # A prefix can prove a minimum, never zero in the unobserved tail.
    known = [(gap["start"], gap["start"] + gap["frames"]) for gap in trace["intervals"]]
    earliest = known[-1][1] + 1 if trace["omitted"] else total
    retained = second_counts(known, seconds)
    for i, (visible, measured) in enumerate(zip(retained, shared, strict=True)):
        possible = max(0, (i+1)*RATE - max(earliest, i*RATE))
        if not visible <= measured <= visible + possible:
            raise ValueError("pulse seconds contradict retained shared gaps")
    counts["retained_shared_by_second"] = retained
    counts["omitted_shared_by_second"] = [n-v for n, v in zip(shared, retained, strict=True)]
    counts["any_missing"] = sum(inputs[name]["missing"] for name in names) - both
    return counts


class TraceLimit(ValueError):
    """Validated aggregate evidence exists, but at least one gap history is incomplete."""


def require_complete_trace(output, row, records, lower, upper, nodes, *, probe_window=None):
    """Preserve aggregate xrun counts but fail before assigning any individual frame."""
    if limits := trace_limits(output):
        row.update(stage="trace-limit", trace_limit=limits)
        options = dict(separate="shared", switch=True)
        verify(records, lower, upper, nodes, options)
        row["aggregate_profiles"] = options["drivers"]
        if row.get("event") == "pulses":
            row["aggregate_pulses"] = limited_pulse_counts(output, limits, row["exit"])
        if probe_window is not None:
            start, end = probe_window
            if not start <= lower < upper <= end:
                raise ValueError("worker observation outside probe lifetime")
            from pipewire_retry_recording import FOLLOWER
            outer = dict(separate="shared", switch=True)
            cycles = verify(records, start, end, nodes, outer)
            intervals = {}
            for name, observations in cycles.items():
                total = outer["drivers"][name]["xruns"]
                # No timestamp jumps can be assigned when the history is incomplete.
                timeline = counter_timeline(observations, FOLLOWER[name], [], [], total)
                intervals[name] = xrun_intervals(observations, timeline["changes"], lower, upper,
                                                 options["drivers"][name]["xruns"], total)
            row.update(aggregate_probe_profiles=outer["drivers"], xrun_intervals=intervals)
        raise TraceLimit("omitted gap intervals prevent per-frame pressure analysis")


def profile_pressure(output, row, records, lower, upper, nodes, *, probe_window=None):
    options = dict(separate="shared", switch=True)
    cycles = verify(records, lower, upper, nodes, options)
    mixed = shared_frames(output)
    row["shared_frames"] = len(mixed)
    links = {}
    for name, observations in cycles.items():
        track = row[name]
        if len(mixed) > sum(track[k] for k in ("expired", "holes", "underrun")):
            raise ValueError("shared frames exceed track loss")
        track["edges"], track["shared"] = pressure_edges(
            output, name, track, observations, mixed, boundaries=row.get("boundaries", {}).get(name),
            links=links)
        track["profile"] = options["drivers"][name]
        track["pressure"] = pressure_totals(track["edges"])
    row["shared_scheduling"] = joint_loss(mixed, links)
    if probe_window is not None:
        start, end = probe_window
        if not start <= lower < upper <= end:
            raise ValueError("worker observation outside probe lifetime")
        row["extended"] = extended_pressure(output, row, records, start, end, nodes, mixed,
                                            worker_window=(lower, upper))
