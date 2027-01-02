"""Compare one release test binary with and without worker tracing on generated audio."""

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
from typing import NamedTuple

REMOTE = "ruststudio-audio-test"
NODES = ("ruststudio-system", "ruststudio-mic")
PORTS = ("{ direction: Input, mode: dsp, format: { mediaType: audio, "
         "mediaSubtype: raw, format: F32P, rate: 48000, channels: 2, position: [ FL, FR ] } }")


def stop(child):
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=2)
        except sp.TimeoutExpired:
            child.kill()
            child.wait()


def wait_for(child, read):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and child.poll() is None:
        value = read()
        if value:
            return value
        time.sleep(.02)
    raise RuntimeError("private graph not ready")


def worker(proc):
    names = {str(t / "schedstat") for t in (proc / "task").iterdir()
             if (t / "comm").read_bytes().strip() == b"pipewire-audio"}
    opened = set()
    for fd in (proc / "fd").iterdir():
        try:
            opened.add(os.readlink(fd))
        except FileNotFoundError:
            continue
    found = names & opened
    if len(found) > 1:
        raise ValueError("ambiguous worker")
    return found.pop() if found else None


def sample(handle):
    start = time.monotonic_ns()
    values = tuple(map(int, os.pread(handle.fileno(), 128, 0).split()))
    end = time.monotonic_ns()
    if len(values) != 3 or min(values) < 0:
        raise ValueError("invalid schedstat")
    return start, end, values


def group_sample(tasks, handles):
    """Read the same open schedstat handles at both ends, including idle threads."""
    start = time.monotonic_ns()
    values = {task: sample(handle)[2] for task, handle in handles.items()}
    end = time.monotonic_ns()
    if not values or set(tasks.iterdir()) != values.keys():
        raise ValueError("encoder thread group changed")
    return start, end, values


def group_delta(first, last):
    start, lower, before = first
    upper, end, after = last
    if not before or before.keys() != after.keys() or not start <= lower < upper <= end:
        raise ValueError("unmatched encoder snapshots")
    totals = [0, 0, 0]
    active = 0
    for task, prior in before.items():
        delta = [b - a for a, b in zip(prior, after[task], strict=True)]
        if len(delta) != 3 or min(delta) < 0:
            raise ValueError("invalid encoder counters")
        active += int(delta[0] > 0)
        for i, value in enumerate(delta):
            totals[i] += value
    # Runnable waits on distinct threads may overlap. Only CPU time is
    # additive on a single logical CPU. Keep the sampling bounds as well.
    return dict(threads=len(before), active=active, cpu_ns=totals[0], wait_ns=totals[1],
                slices=totals[2], inner_ns=upper-lower, outer_ns=end-start)


def frame_count(progress):
    # Read complete progress records without changing the encoder's file position.
    data = os.pread(progress.fileno(), 1 << 20, 0)
    frames = re.findall(rb"^frame=(\d+)\n", data, re.M)
    return int(frames[-1]) if frames else 0


def latency_trials():
    # Reverse the entire block after switching logical CPU. Keep the
    # encoder and capture worker together throughout both blocks.
    first = [(960, 0), (1024, 19), (2048, 0), (960, 19), (1024, 0), (2048, 19)]
    return first + first[::-1]


def channel_load_trials():
    # Keep the worker on the same logical CPU within each pair. Alternate
    # order and exercise one microphone and one monitor channel on each CPU.
    routes = ("system-FL", "microphone-FR", "microphone-FL", "system-FR")
    modes = ("shared", "separate")
    return [(route, mode) for i, route in enumerate(routes)
            for mode in (modes if i % 2 == 0 else modes[::-1])]


def placement(allowed, mode, attempt, *, block_size=4):
    # Reverse logical CPU roles in the second block. Each worker stays on
    # one CPU throughout a block, only the encoder's placement changes.
    if mode not in ("shared", "separate"):
        return None
    if len(allowed) < 2:
        raise ValueError("placement requires two logical CPUs")
    pair = sorted(allowed)[:2]
    index = (attempt - 1) // block_size
    return pair[index], pair[index if mode == "shared" else 1 - index]


def check_placement(probe, path, encoder, cpus, *, apply=False):
    proc = Path("/proc") / str(probe.pid)
    worker_cpu, encoder_cpu = cpus
    allowed = os.sched_getaffinity(0)
    task = Path(path).parent
    tid = int(task.name)
    if (task.parent != proc / "task" or tid == probe.pid or probe.poll() is not None
            or worker(proc) != path or os.sched_getaffinity(probe.pid) != allowed
            or not {worker_cpu, encoder_cpu} <= allowed):
        raise ValueError("unexpected capture identity or CPU set")
    if apply:
        if os.sched_getaffinity(tid) != allowed:
            raise ValueError("unexpected initial worker placement")
        os.sched_setaffinity(tid, {worker_cpu})
    if worker(proc) != path or os.sched_getaffinity(tid) != {worker_cpu}:
        raise ValueError("worker placement changed")
    tasks = list((Path("/proc") / str(encoder.pid) / "task").iterdir())
    if (encoder.poll() is not None or not tasks or
            any(os.sched_getaffinity(int(t.name)) != {encoder_cpu} for t in tasks)):
        raise ValueError("encoder placement changed")


def check_encoder_nice(encoder, tasks, target, *, batch=False):
    """Check all FFmpeg threads, including sleeping helpers, at both snapshots."""
    if type(target) is not int or target not in (0, 10, 19):
        raise ValueError("invalid encoder nice value")
    if type(batch) is not bool or batch and target != 0:
        raise ValueError("batch trial needs unchanged nice")
    policy = os.SCHED_BATCH if batch else os.SCHED_OTHER
    tids = {int(task.name) for task in tasks}
    if (encoder.poll() is not None or encoder.pid not in tids
            or any(os.getpriority(os.PRIO_PROCESS, tid) != target
                   or os.sched_getscheduler(tid) != policy for tid in tids)):
        raise ValueError("encoder priority or scheduling policy changed")


def capture_nice(probe, path, encoder, target, *, apply=False, encoder_nice=0):
    """Only lower the identified private capture thread for its own lifetime."""
    task = Path(path).parent
    tid = int(task.name)
    proc = Path("/proc") / str(probe.pid)
    if (target not in (0, 19) or task.parent != proc / "task" or tid == probe.pid
            or probe.poll() is not None or encoder.poll() is not None or worker(proc) != path
            or os.getpriority(os.PRIO_PROCESS, probe.pid) != 0
            or os.getpriority(os.PRIO_PROCESS, encoder.pid) != encoder_nice
            or os.sched_getscheduler(tid) != os.SCHED_OTHER):
        raise ValueError("unexpected private worker or scheduling policy")
    if apply:
        if os.getpriority(os.PRIO_PROCESS, tid) != 0:
            raise ValueError("unexpected initial capture priority")
        if target:
            os.setpriority(os.PRIO_PROCESS, tid, target)
    if os.getpriority(os.PRIO_PROCESS, tid) != target or worker(proc) != path:
        raise ValueError("capture priority changed")


def observe(probe, row, progress, encoder, cpus, interrupt=None):
    proc = Path("/proc") / str(probe.pid)
    path = wait_for(probe, lambda: worker(proc))
    if cpus:
        check_placement(probe, path, encoder, cpus, apply=True)
        if "worker_nice" in row:
            capture_nice(probe, path, encoder, row["worker_nice"], apply=True,
                         encoder_nice=row.get("encoder_nice", 0))
    with open(path, "rb") as handle, ExitStack() as stack:
        time.sleep(.1)
        if cpus:
            tasks = Path("/proc") / str(encoder.pid) / "task"
            handles = {t: stack.enter_context((t / "schedstat").open("rb")) for t in tasks.iterdir()}
            if "encoder_nice" in row:
                check_encoder_nice(encoder, handles, row["encoder_nice"])
        start, lower, first = sample(handle)
        if progress:
            first_frame = frame_count(progress)
        if cpus:
            initial = group_sample(tasks, handles)
        if interrupt is not None:
            time.sleep(.9)
            interrupt()
            time.sleep(.85)
        elif row["mode"] == "pause":
            time.sleep(.9)
            # Positive control on the private test child only. The driver,
            # profiler and observer keep running.
            stopped = time.monotonic_ns()
            try:
                probe.send_signal(signal.SIGSTOP)
                time.sleep(.065)
            finally:
                probe.send_signal(signal.SIGCONT)
            row["pause_request_ns"] = time.monotonic_ns() - stopped
            time.sleep(1.035)
        else:
            time.sleep(2)
        if cpus:
            final = group_sample(tasks, handles)
            row["encoder"] = group_delta(initial, final)
        if progress:
            row["encoded_frames"] = frame_count(progress) - first_frame
            if row["encoded_frames"] <= 0:
                raise RuntimeError("encoder did not advance")
        upper, end, last = sample(handle)
        if cpus:
            check_placement(probe, path, encoder, cpus)
            if "encoder_nice" in row:
                check_encoder_nice(encoder, handles, row["encoder_nice"])
            if "worker_nice" in row:
                capture_nice(probe, path, encoder, row["worker_nice"], encoder_nice=row.get("encoder_nice", 0))
        if worker(proc) != path or any(a > b for a, b in zip(first, last)):
            raise ValueError("worker changed or counters reset")
    cpu, wait, slices = (b - a for a, b in zip(first, last))
    return lower, upper, dict(cpu_ns=cpu, wait_ns=wait, slices=slices,
                              inner_ns=upper-lower, outer_ns=end-start)


class Step(NamedTuple):
    before: int
    after: int
    frames: int
    missing: int
    dispatch: int
    wait: int | None


def read_steps(text, audio):
    result = {}
    for key in ("system", "microphone"):
        pattern = rf"^step {key} (\d+) (\d+) (\d+) (\d+) (\d+) (\d+|-)$"
        steps = [Step(int(a), int(b), int(n), int(g), int(d), None if w == "-" else int(w))
                 for a, b, n, g, d, w in re.findall(pattern, text, re.M)]
        if (len(steps) != audio[key]["packets"] - 1 or any(s.frames == 0 for s in steps)
                or any(a.after != b.before for a, b in zip(steps, steps[1:]))
                or sum(s.missing > 0 for s in steps) != audio[key]["gaps"]
                or sum(s.missing for s in steps) != audio[key]["missing"]):
            raise ValueError("invalid packet trace")
        result[key] = steps
    return result


def tick_index(rows, node):
    indices = {}
    for stamp, _, _, followers in rows:
        tick = (stamp * 48000 + 500000000) // 1000000000
        # A repeated rounded graph clock cannot identify one cycle.
        indices[tick] = None if tick in indices else followers[node][1]
    return indices


def cadence(indices, steps):
    # Normalize each measurement by the previous packet's audio duration.
    # A repeated dispatch can deliver several packets with just one worker read.
    result = dict(matched=0, wait_samples=0, wait_peak_ns=None, dispatch_peak_ns=None,
                  min_frames=None, max_frames=None, half_wait=0, full_wait=0,
                  long_dispatch=0, long_gaps=0, long_rises=0)
    for step in steps:
        a, b = indices.get(step.before), indices.get(step.after)
        if a is None or b is None or step.before >= step.after:
            continue
        result["matched"] += 1
        result["min_frames"] = min(result["min_frames"] or step.frames, step.frames)
        result["max_frames"] = max(result["max_frames"] or 0, step.frames)
        result["dispatch_peak_ns"] = max(result["dispatch_peak_ns"] or 0, step.dispatch)
        period = step.frames * 1_000_000_000
        if step.dispatch * 48000 * 2 >= 3 * period:
            result["long_dispatch"] += 1
            result["long_gaps"] += int(step.missing > 0)
            result["long_rises"] += int(b > a)
        if step.wait is not None:
            result["wait_samples"] += 1
            result["wait_peak_ns"] = max(result["wait_peak_ns"] or 0, step.wait)
            result["half_wait"] += int(step.wait * 48000 * 2 >= period)
            result["full_wait"] += int(step.wait * 48000 >= period)
    return result


def wait_edges(indices, steps):
    """Compare the same follower edges, including delayed packets with no loss."""
    bins = {key: dict(edges=0, rises=0, gaps=0, gap_rises=0)
            for key in ("short", "half", "full", "unmeasured")}
    for step in steps:
        a, b = indices.get(step.before), indices.get(step.after)
        if a is None or b is None or b < a or step.before >= step.after:
            continue
        key = "unmeasured"
        if step.wait is not None:
            duration = step.frames * 1_000_000_000
            waited = step.wait * 48000
            key = "full" if waited >= duration else "half" if 2 * waited >= duration else "short"
        bucket = bins[key]
        bucket["edges"] += 1
        bucket["rises"] += int(b > a)
        bucket["gaps"] += int(step.missing > 0)
        bucket["gap_rises"] += int(b > a and step.missing > 0)
    return bins


def match_edges(indices, events):
    result = dict(rise=0, flat=0, unknown=0, frames_with_rise=0, peak_wait_ns=None)
    for start, stop, length, wait in events:
        a, b = indices.get(start), indices.get(stop)
        if a is None or b is None or start >= stop:
            result["unknown"] += 1
            continue
        if b > a:
            result["rise"] += 1
            result["frames_with_rise"] += length
        else:
            result["flat"] += 1
        if wait is not None:
            result["peak_wait_ns"] = max(result["peak_wait_ns"] or 0, wait)
    return result


class ProfileBreak(ValueError):
    def __init__(self, before, after, step):
        super().__init__("profiler discontinuity")
        self.before = before
        self.after = after
        self.step = step


def _counter_rows(records, lower, upper, *, allow_equal, allow_skips=False, nodes=NODES):
    """Preserve profiler order and validate every follower, including repeated timestamps."""
    def number(item, key):
        value = item[key]
        if type(value) is not int or value < 0:
            raise ValueError("invalid counter")
        return value

    rows = []
    count = current = None
    for item in records:
        kind = item.get("type")
        if kind == "info":
            count = number(item, "count")
            current = None
        elif kind == "clock":
            stamp = number(item, "nsec")
            current = None
            if lower <= stamp <= upper:
                if count is None or item["rate"] != "1/48000":
                    raise ValueError("unmatched clock")
                current = {}
                rows.append((stamp, count, number(item, "id"), current))
            count = None
        elif kind == "follower" and current is not None and item["name"] in nodes:
            name = item["name"]
            if name in current:
                raise ValueError("duplicate follower")
            current[name] = (number(item, "id"), number(item, "xrun_count"))
    if len(rows) < 2:
        raise ValueError("no complete interval")
    for (t, n, clk, a), (u, m, other, b) in zip(rows, rows[1:]):
        if clk != other:
            raise ValueError("profiler discontinuity")
        if u < t or (u == t and not allow_equal) or m <= n or (not allow_skips and m != n + 1):
            raise ProfileBreak(t, u, m - n)
        for name in nodes:
            if name not in a or name not in b or a[name][0] != b[name][0] or a[name][1] > b[name][1]:
                raise ValueError("follower discontinuity")
    return rows


def _gap_counter_bounds(rows, lower, upper, pairs, node):
    """Compare all admissible readings at the two recorded 48 kHz ticks."""
    def ticks(ns):
        return (ns * 48000 + 500_000_000) // 1_000_000_000

    # Ignore the ticks containing the sampling boundaries: a candidate
    # from the same rounded tick might lie outside the observed interval.
    left, right = ticks(lower), ticks(upper)
    wanted = {tick for pair in pairs for tick in pair if left < tick < right}
    ranges = {}
    for stamp, _, _, followers in rows:
        tick = ticks(stamp)
        if tick in wanted:
            count = followers[node][1]
            # _counter_rows already checked order, identity and monotonicity.
            interval = ranges.setdefault(tick, [count, count, 0])
            interval[1] = count
            interval[2] += 1

    bounds = []
    for start, stop in pairs:
        if start >= stop or start not in ranges or stop not in ranges:
            bounds.append(None)
            continue
        a, b = ranges[start], ranges[stop]
        bounds.append(dict(minimum=b[0]-a[1], maximum=b[1]-a[0], observations=[a[2], b[2]]))
    return bounds


def uninterrupted_gap_bounds(records, lower, upper, gap_pairs):
    """Use only complete packet brackets strictly clear of skipped profiler records."""
    from pipewire_cycles import ticks

    rows = _counter_rows(records, lower, upper, allow_equal=True, allow_skips=True)
    skips = []
    for a, b in zip(rows, rows[1:]):
        if b[1] > a[1]+1:
            if len(skips) >= 64:
                return None
            skips.append((a[0], b[0], b[1]-a[1]-1))
    if not skips:
        return None
    # Both bordering ticks are ambiguous: skipped observations may
    # round onto either tick. Never join counters across the break.
    gaps = {}
    for name, node in zip(("system", "microphone"), NODES, strict=True):
        pairs = gap_pairs[name]
        bounds = _gap_counter_bounds(rows, lower, upper, pairs, node)
        gaps[name] = [None if any(x <= ticks(b) and ticks(a) <= y for a, b, _ in skips) else bound
                      for (x, y), bound in zip(pairs, bounds, strict=True)]
    return dict(skips=[dict(offset_ns=a-lower, span_ns=b-a, missing=n) for a, b, n in skips],
                gap_bounds=gaps)


def unaligned_xruns(records, lower, upper, *, gap_pairs=None, packets=None):
    """Bound runs of repeated times using only distinct, unique observations."""
    rows = _counter_rows(records, lower, upper, allow_equal=True)
    repeats = sum(a[0] == b[0] for a, b in zip(rows, rows[1:]))
    if not repeats or rows[0][0] == rows[1][0] or rows[-2][0] == rows[-1][0]:
        raise ValueError("need interior repeats and unique endpoint times")
    # Two adjacent groups of repeated timestamps share a single bracket
    # unless a unique observation separates them. Never split a counter
    # change inside a bracket, even if the sequence numbers are consecutive.
    start = 0
    windows = edges = span = 0
    indices = []
    if packets is not None:
        from repeat_clocks import WINDOW_LIMIT, repeat_details
        if gap_pairs is None:
            raise ValueError("missing packet clocks")
    names = dict(zip(("system", "microphone"), NODES, strict=True))
    enclosed = dict.fromkeys(names, 0)
    for i in range(1, len(rows)):
        stamp = rows[i][0]
        if stamp == rows[i-1][0] or i+1 < len(rows) and stamp == rows[i+1][0]:
            continue
        if i > start+1:
            windows += 1
            if packets is not None and len(indices) < WINDOW_LIMIT:
                indices.append((start, i))
            edges += i-start
            span += stamp-rows[start][0]
            for key, name in names.items():
                enclosed[key] += rows[i][3][name][1] - rows[start][3][name][1]
        start = i
    totals = {key: rows[-1][3][name][1] - rows[0][3][name][1] for key, name in names.items()}
    result = dict(observations=len(rows), repeated_edges=repeats, span_ns=rows[-1][0]-rows[0][0],
                  xruns=totals, repeat_windows=dict(count=windows, edges=edges, span_ns=span, xruns=enclosed),
                  outside_xruns={key: totals[key]-enclosed[key] for key in names})
    if gap_pairs is not None:
        from repeat_clocks import gap_brackets
        result["gap_bounds"] = {key: _gap_counter_bounds(rows, lower, upper, gap_pairs[key], node)
                                for key, node in names.items()}
        result["gap_brackets"] = gap_brackets(rows, lower, upper, names, gap_pairs, result["gap_bounds"])
    if packets is not None:
        result["repeat_details"] = repeat_details(records, lower, upper, indices, rows, names, gap_pairs, packets)
        result["omitted_windows"] = windows - len(indices)
    return result


def counters(records, lower, upper, steps=None, *, matched=None):
    """Require uninterrupted observations of both followers inside the sample."""
    rows = _counter_rows(records, lower, upper, allow_equal=False)
    result = dict(cycles=len(rows), span_ns=rows[-1][0]-rows[0][0],
                **{key: rows[-1][3][name][1] - rows[0][3][name][1]
                  for key, name in zip(("system", "microphone"), NODES)})
    if matched is not None:
        for key, name in zip(("system", "microphone"), NODES):
            matched[key] = tick_index(rows, name)
    if steps is not None:
        result["gaps"], result["cadence"] = {}, {}
        for key, name in zip(("system", "microphone"), NODES):
            indices = matched[key] if matched is not None else tick_index(rows, name)
            events = ((s.before, s.after, s.missing, s.wait) for s in steps[key] if s.missing)
            result["gaps"][key] = match_edges(indices, events)
            result["cadence"][key] = cadence(indices, steps[key])
    return result


def link_losses(text, steps, mix, indices, *, offsets=None):
    """Join only matching sample positions on the same endpoint. Publish counts."""
    start, = re.findall(r"^mix-start (\d+)$", text, re.M)
    start = int(start)
    stop = start + mix["frames"]
    result = {}
    routes = []
    for name in ("system", "microphone"):
        events = [(int(i), int(first)) for i, first in
                  re.findall(rf"^raw-gap {name} (\d+) (\d+)$", text, re.M)]
        if [i for i, _ in events] != [i for i, s in enumerate(steps[name]) if s.missing]:
            raise ValueError("unmatched raw gap")
        # Bound the work by the mix interval even across a large clock jump.
        # Multiple candidate gaps after a reset must not double-count samples.
        mixed = set()
        last = start - 1
        for first, end in re.findall(rf"^mix-gap {name} (\d+) (\d+)$", text, re.M):
            first, end = int(first), int(end)
            if not last < first < end <= stop:
                raise ValueError("noncanonical mix interval")
            mixed.update(range(first, end))
            last = end
        if len(mixed) != mix[name]:
            raise ValueError("incomplete mix intervals")
        owner = {}
        for i, first in events:
            end = first + steps[name][i].missing
            for pos in range(max(start, first), min(stop, end)):
                if pos in mixed:
                    owner[pos] = i if pos not in owner else None
        ticks = indices.get(name, {})
        rises = set()
        counts = dict(unmatched=len(mixed) - len(owner), ambiguous=0, unknown=0,
                      flat=0, rise=0, rise_wait_unknown=0, rise_half_wait=0, rise_peak_wait_ns=None)
        for pos, index in owner.items():
            if index is None:
                counts["ambiguous"] += 1
                continue
            step = steps[name][index]
            a, b = ticks.get(step.before), ticks.get(step.after)
            if a is None or b is None or step.before >= step.after or b < a:
                counts["unknown"] += 1
            elif a == b:
                counts["flat"] += 1
            else:
                rises.add(pos)
                counts["rise"] += 1
                if step.wait is None:
                    counts["rise_wait_unknown"] += 1
                else:
                    counts["rise_peak_wait_ns"] = max(counts["rise_peak_wait_ns"] or 0, step.wait)
                    counts["rise_half_wait"] += int(step.wait * 2 * 48000 >= step.frames * 1_000_000_000)
        if offsets is not None:
            # Keep the offsets local. A missing scheduler read must never count
            # as a long wait, even when the follower counter rose.
            waited = set()
            for pos in rises:
                step = steps[name][owner[pos]]
                if step.wait is not None and step.wait * 48000 >= step.frames * 1_000_000_000:
                    waited.add(pos - start)
            offsets[name] = ({pos - start for pos in rises}, waited)
        result[name] = counts
        routes.append((mixed, rises))
    if len(routes[0][0] & routes[1][0]) != mix["both"]:
        raise ValueError("shared positions disagree")
    shared = routes[0][0] & routes[1][0]
    common = routes[0][1] & routes[1][1]
    result["both_rise"] = len(common)
    # Match SharedGaps::longest, including the first of equally long runs.
    longest = range(0)
    for first in sorted(pos for pos in shared if pos - 1 not in shared):
        end = first + 1
        while end in shared:
            end += 1
        if end - first > len(longest):
            longest = range(first, end)
    result["longest"] = dict(frames=len(longest), both_rise=len(common.intersection(longest)))
    return result


def capture_window(records, steps, text, mix, *, offsets=None):
    """Extend only the profiler comparison. Do not extrapolate /proc reads."""
    if not all(steps.values()) or any(s.after <= s.before for track in steps.values() for s in track):
        raise ValueError("non-increasing packet clocks")
    first = min(track[0].before for track in steps.values())
    last = max(track[-1].after for track in steps.values())
    # Invert tick_index exactly, including every nanosecond that rounds to
    # either endpoint so a duplicate clock cannot become a unique match.
    def boundary(tick):
        return (tick * 1_000_000_000 - 500_000_000 + 47999) // 48000

    indices = {}
    profile = counters(records, boundary(first), boundary(last + 1) - 1, steps, matched=indices)
    result = dict(cycles=profile["cycles"], span_ns=profile["span_ns"],
                  links=link_losses(text, steps, mix, indices, offsets=offsets))
    for name, track in steps.items():
        result[name] = dict(edges=len(track), matched=profile["cadence"][name]["matched"],
                            xruns=profile[name], waits=wait_edges(indices[name], track))
    return result


def parse_audio(text):
    pattern = r"pair polls (\d+) peak_other_ns (\d+)"
    polls, peak = map(int, re.search(pattern, text).groups())
    result = dict(polls=polls, peak_other_ns=peak)
    for key in ("system", "microphone"):
        values = re.search("pair " + key + r"((?: \d+){6})", text)[1]
        fields = ("packets", "frames", "gaps", "missing", "overlaps", "traced")
        result[key] = dict(zip(fields, map(int, values.split()), strict=True))
    return result


def parse_mix(text):
    line, = re.findall(r"^mix (\d+) (\d+) (\d+) (\d+) (\d+) (\d+|-)$", text, re.M)
    frames, system, mic, shared, skipped = map(int, line[:5])
    recovery = None if line[5] == "-" else int(line[5])
    if (frames % 480 or not frames or shared > min(system, mic)
            or system + mic - shared > frames
            or recovery is not None and (not shared or recovery + 2400 > frames)):
        raise ValueError("invalid corrected coverage")
    return dict(frames=frames, system=system, microphone=mic, both=shared,
                skipped=skipped, recovery=recovery)


def coverage(system, mic, both, late_system, late_mic):
    if (not 0 <= both <= min(system, mic) or system + mic - both > 120000
            or not 0 <= late_system <= system or not 0 <= late_mic <= mic):
        raise ValueError("invalid playout deadline coverage")
    return dict(system=system, microphone=mic, both=both,
                late_system=late_system, late_microphone=late_mic)


def parse_lookahead(text, deadlines):
    records = {}
    for line in text.splitlines():
        if not line.startswith("lookahead "):
            continue
        _, fps, bound, system, mic, both, late_system, late_mic = line.split()
        edge = coverage(*map(int, (system, mic, both, late_system, late_mic)))
        normal = deadlines[fps]
        ms = None if bound == "-" else int(bound)
        if (fps in records or ms is not None and not 0 <= ms <= 50
                or (ms is None) != bool(normal["system"] or normal["microphone"])
                or ms is None and edge != normal
                or (ms == 0) != (edge["system"] == edge["microphone"] == 0)):
            raise ValueError("inconsistent lookahead boundary")
        records[fps] = dict(complete_from_ms=ms, edge=edge)
    if set(records) != {"30", "60"}:
        raise ValueError("incomplete lookahead comparison")
    return records


def parse_deadlines(text, mode):
    records = {}
    for line in text.splitlines():
        if not line.startswith("deadline "):
            continue
        fps, hold, system, mic, both, late_system, late_mic = map(int, line.split()[1:])
        key = f"{fps}-held" if hold else str(fps)
        if hold not in (0, 1) or key in records:
            raise ValueError("invalid playout deadline mode")
        records[key] = coverage(system, mic, both, late_system, late_mic)
    expected = {"30", "60"}
    if mode == "idle":
        expected.update(("30-held", "60-held"))
    if set(records) != expected:
        raise ValueError("incomplete playout comparison")
    if mode == "idle":
        for fps in ("30", "60"):
            normal, held = records[fps], records[fps + "-held"]
            extra = held["microphone"] - normal["microphone"]
            if (held["system"] != normal["system"] or held["late_system"] != normal["late_system"]
                    or extra <= 0 or held["late_microphone"] - normal["late_microphone"] != extra):
                raise ValueError("held microphone packets were not accounted for as late")
    return records


def parse_origin(text, deadlines, lookahead):
    origin, = (line for line in text.splitlines() if line.startswith("origin "))
    delay, callback, frames = map(int, origin.split()[1:])
    media = "\n".join(line.removeprefix("media-") for line in text.splitlines()
                      if line.startswith("media-"))
    normal = parse_deadlines(media, "media")
    limits = parse_lookahead(media, normal)
    if delay == 0 and (any(normal[k] != deadlines[k] for k in normal) or limits != lookahead):
        raise ValueError("identical origins disagree")
    return dict(callback_minus_media_ns=delay, mic_minus_system_ns=callback,
                mic_minus_system_frames=frames, deadlines=normal, lookahead=limits)


def parse_loopback(text, mix):
    row, = re.findall(r"^loopback (\d+) (\d+) (\d+) (\d+) (\d+) (\d+) (\d+)$", text, re.M)
    frames, padding, error, gap, before, center, after = map(int, row)
    if (frames != mix["frames"] or padding >= 1024 or error > 200000
            or gap > mix["both"] or bool(gap) != bool(mix["both"])
            or (not gap and (before or center or after))):
        raise ValueError("inconsistent AAC round trip")
    return dict(frames=frames, padding=padding, relative_error_ppm=error, gap=gap,
                rms_millionths=[before, center, after] if before or center or after else None)


def verify_mix(mix, mode):
    skipped = mix["skipped"]
    if mode in ("skip-system", "skip-microphone"):
        name = mode.removeprefix("skip-")
        if not skipped or mix[name] != skipped or mix["both"] or mix["system"] + mix["microphone"] != skipped:
            raise ValueError("unexpected isolated omission")
    elif skipped:
        raise ValueError("unexpected omitted packet")
    elif mode in ("shared", "separate"):
        # Loss under load is an observation, not a failed synthetic baseline.
        if mix["frames"] < 120000:
            raise ValueError("mix shorter than playout comparison")
    elif mode == "pause":
        if not mix["both"] or mix["recovery"] is None:
            raise ValueError("missing interruption or joint recovery")
    elif mix["system"] or mix["microphone"]:
        raise ValueError("incomplete baseline")


def measure(binary, row, *, mix_check=False):
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        env = dict(os.environ, PIPEWIRE_REMOTE=REMOTE, PIPEWIRE_RUNTIME_DIR=str(root),
                   XDG_RUNTIME_DIR=str(root), RUSTSTUDIO_PRIVATE_OBSERVE_WORKER="1",
                   RUSTSTUDIO_PRIVATE_TRACE_GAPS=str(int(row["trace"])))

        tones = "channel" in row or row.get("channel_loss")
        if tones:
            env.update(RUSTSTUDIO_PRIVATE_MIX_AAC="1", RUSTSTUDIO_PRIVATE_CHANNELS="1")
        if mix_check:
            env["RUSTSTUDIO_PRIVATE_MIX"] = row["mode"]
        else:
            env.pop("RUSTSTUDIO_PRIVATE_MIX", None)

        def spawn(*args, out=sp.DEVNULL):
            child = sp.Popen(args, env=env, cwd=root, stdout=out, stderr=sp.STDOUT)
            stack.callback(stop, child)
            return child

        def run(*args):
            return sp.check_output(args, env=env, cwd=root, stderr=sp.DEVNULL, timeout=3)

        def nodes():
            graph = {v["info"]["props"].get("node.name"): v["id"]
                     for v in json.loads(run("pw-dump")) if v["type"] == "PipeWire:Interface:Node"}
            return graph if all(k in graph for k in NODES) else None

        def link(source, dest):
            for channel in ("FL", "FR"):
                run("pw-link", source + "_" + channel, dest + "_" + channel)

        progress = encoder = None
        request = row.get("capture_frames", 960)
        env["RUSTSTUDIO_PRIVATE_CAPTURE_FRAMES"] = str(request)
        cpus = placement(os.sched_getaffinity(0), row["mode"], row["attempt"],
                         block_size=6 if "capture_frames" in row else 4)
        if row["mode"] == "encode" or cpus:
            row["stage"] = "encoder"
            progress = stack.enter_context(tempfile.TemporaryFile())
            prefix = ["taskset", "-c", str(cpus[1])] if cpus else []
            encoder = spawn(*prefix, "ffmpeg", "-nostdin", "-loglevel", "error", "-nostats",
                            "-stats_period", "0.1", "-progress", "pipe:1", "-re",
                            "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=30",
                            "-an", "-c:v", "libx264", "-preset", "veryfast",
                            "-threads", "2", "-bf", "0", "-g", "60", "-tune", "zerolatency",
                            "-f", "null", "-", out=progress)
            wait_for(encoder, lambda: frame_count(progress) >= 6)
        row["stage"] = "daemon"
        config = Path(__file__).with_name("pipewire-audio.conf").read_text()
        marker = "{ name = libpipewire-module-metadata }"
        conf = root / "profile.conf"
        conf.write_text(config.replace(marker, marker + "\n    { name = libpipewire-module-profiler }"))
        daemon = spawn("pipewire", "-c", conf)
        wait_for(daemon, (root / REMOTE).is_socket)
        row["stage"] = "playback"
        player, mic = "tone-player:capture", "tone-mic:capture"
        if tones:
            from channel_mix import fixture

            def start_tone(name, hz):
                row["stage"] = name
                path = root / (name + ".wav")
                fixture(path, hz)
                child = spawn("pw-play", "--target", "0", "-P",
                              "{ media.class=Audio/Source node.name=" + name + " }", path)

                def find_node():
                    return next((v["id"] for v in json.loads(run("pw-dump"))
                                 if v["type"] == "PipeWire:Interface:Node"
                                 and v["info"]["props"].get("node.name") == name), None)

                node = wait_for(child, find_node)
                run("pw-cli", "set-param", str(node), "PortConfig", PORTS.replace("Input", "Output"))
                ports = run("pw-link", "-o").decode().splitlines()
                prefix, = [name + ":" + role for role in ("output", "capture")
                           if all(name + ":" + role + "_" + side in ports for side in ("FL", "FR"))]
                return prefix

            player = start_tone("check-system", 600)
            mic = start_tone("check-mic", 1600)
        link(player, "test-output:playback")
        raw = stack.enter_context(tempfile.TemporaryFile(mode="w+"))
        profile = spawn("pw-profiler", "-J", "-r", REMOTE, out=raw)
        output = stack.enter_context(tempfile.TemporaryFile(mode="w+"))
        row["stage"] = "discovery"
        probe = spawn(binary, "--ignored", "--nocapture", "--test-threads=1",
                      "compare_private_audio_worker", out=output)
        graph = wait_for(probe, nodes)
        row["stage"] = "links"
        for key in NODES:
            run("pw-cli", "set-param", str(graph[key]), "PortConfig", PORTS)
        link("test-output:monitor", "ruststudio-system:input")
        link(mic, "ruststudio-mic:input")

        def interrupt():
            if row["channel"] is None:
                time.sleep(.12)
                return
            route, side = row["channel"].split("-")
            source, sink = {"system": ("test-output:monitor", "ruststudio-system:input"),
                            "microphone": (mic, "ruststudio-mic:input")}[route]
            ports = (source + "_" + side, sink + "_" + side)
            run("pw-link", "-d", *ports)
            time.sleep(.12)
            if not row["sustained"]:
                run("pw-link", *ports)

        row["stage"] = "sampling"
        lower, upper, row["worker"] = observe(probe, row, progress, encoder, cpus,
                                              interrupt if "channel" in row else None)
        row["stage"] = "delivery"
        code = probe.wait(timeout=12 if env.get("RUSTSTUDIO_PRIVATE_MIX_AAC") == "1" else 6)
        output.seek(0)
        text = output.read()
        if "capture_frames" in row and re.findall(r"capture-request (\d+)", text) != [str(request)]:
            raise ValueError("capture request mismatch")
        row.update(parse_audio(text))
        steps = read_steps(text, row)
        if progress and encoder.poll() is not None:
            raise RuntimeError("encoder exited early")
        if code:
            if env.get("RUSTSTUDIO_PRIVATE_MIX_AAC") == "1":
                site = re.search(r"panicked at [^\n]*mix/aac.rs:(\d+):", text)
                if site:
                    row["aac_source_line"] = int(site[1])
            raise RuntimeError("probe failed")
        matched = {}
        records = None
        row["xruns"] = None
        if profile.poll() is None:
            profile.send_signal(signal.SIGINT)
            try:
                if profile.wait(timeout=3):
                    raise ValueError("profiler exit")
                raw.seek(0)
                records = json.load(raw)
                row["xruns"] = counters(records, lower, upper, steps, matched=matched)
            except (ValueError, KeyError, TypeError, AttributeError, sp.TimeoutExpired) as error:
                row["profiler"] = type(error).__name__
        else:
            row["profiler"] = "unavailable"
        if cpus and (not row["xruns"] or not all(
                data["wait_samples"] for data in row["xruns"]["cadence"].values())):
            raise RuntimeError("no matched dispatch timing")
        if "worker_nice" in row:
            row["wait_edges"] = {k: wait_edges(matched[k], v) for k, v in steps.items()}
        if row["mode"] == "pause":
            if not row["xruns"] or not any(g["rise"] for g in row["xruns"]["gaps"].values()):
                raise RuntimeError("control found no gap with a follower xrun")
        if mix_check:
            row["stage"] = "mix"
            row["mix"] = parse_mix(text)
            verify_mix(row["mix"], row["mode"])
            row["links"] = link_losses(text, steps, row["mix"], matched if row["xruns"] else {})
            offsets = {} if row.get("channel_loss") else None
            if records is not None:
                try:
                    row["capture_window"] = capture_window(records, steps, text, row["mix"], offsets=offsets)
                except (ValueError, KeyError, TypeError, AttributeError) as error:
                    row["capture_window_error"] = type(error).__name__
            if row.get("channel_loss") and "capture_window" not in row:
                raise RuntimeError("incomplete capture counters")
            if env.get("RUSTSTUDIO_PRIVATE_MIX_AAC") == "1":
                row["stage"] = "loopback"
                row["aac"] = parse_loopback(text, row["mix"])
                if row["aac"]["gap"] != row["links"]["longest"]["frames"]:
                    raise ValueError("different decoded and observed gaps")
            if tones:
                from channel_mix import verify_mp4
                row["stage"] = "channels"
                verify_mp4(root, text, row, offsets=offsets)
            row["deadlines"] = parse_deadlines(text, row["mode"])
            row["lookahead"] = parse_lookahead(text, row["deadlines"])
            row["origin"] = parse_origin(text, row["deadlines"], row["lookahead"])
        row["stage"] = "complete"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    modes = parser.add_mutually_exclusive_group()
    parser.add_argument("--mix-check", action="store_true",
                        help="check corrected mixing and playout deadlines alone or with --placement")
    parser.add_argument("--channel-loss", action="store_true",
                        help="trace tone loss in the control sequence or a capture scheduling trial")
    modes.add_argument("--channel-mix", action="store_true",
                       help="compare mixed and MP4-decoded signal during a single link cut")
    modes.add_argument("--channel-load", action="store_true",
                       help="compare each transient speaker cut with shared and separate H.264 load")
    modes.add_argument("--latency-sweep", action="store_true",
                       help="compare all three audio latency requests at both capture priorities")
    modes.add_argument("--isolate-worker", action="store_true",
                       help="alternate shared and separate encoder CPUs with capture nice 19")
    modes.add_argument("--worker-nice", action="store_true",
                       help="compare nice 0 and 19 on the private capture thread sharing the encoder CPU")
    modes.add_argument("--placement", action="store_true",
                       help="compare shared and separate logical CPUs under paced encoding")
    modes.add_argument("--load-comparison", action="store_true",
                       help="pair idle and paced H.264 runs and include a pause control")
    parser.add_argument("--pause-control", action="store_true",
                        help="append a private control to the placement comparison")
    args = parser.parse_args()
    if args.pause_control and not args.placement:
        parser.error("--pause-control requires --placement")
    if args.mix_check and args.load_comparison:
        parser.error("--mix-check cannot be combined with --load-comparison")
    if args.channel_loss:
        if args.channel_mix or args.channel_load or args.load_comparison:
            parser.error("--channel-loss requires uninterrupted tones")
        args.mix_check = True
    failed = False
    trials = [("idle", trace) for trace in (False, True, True, False)]
    if args.channel_load:
        args.mix_check = True
        pairs = channel_load_trials()
        trials = [(mode, True) for _, mode in pairs]
        channels = [(route, False) for route, _ in pairs]
    elif args.channel_mix:
        args.mix_check = True
        from channel_mix import ROUTES
        channels = [(None, False)] + [(name, sustained) for name in ROUTES for sustained in (False, True)]
        trials = [("idle", True)] * len(channels)
    elif args.load_comparison:
        first = [("idle", False), ("encode", False), ("encode", True), ("idle", True)]
        trials = first + first[::-1] + [("pause", True)]
    elif args.latency_sweep:
        settings = latency_trials()
        trials = [("shared", True)] * len(settings)
    elif args.worker_nice:
        trials = [("shared", True)] * 8
    elif args.channel_loss and not (args.placement or args.isolate_worker):
        order = ["idle", "skip-system", "pause", "skip-microphone"]
        trials = [(mode, True) for mode in order + order[::-1]]
    elif args.mix_check and not (args.placement or args.isolate_worker):
        trials = [(name, True) for name in ("idle", "skip-system", "skip-microphone", "pause")]
    elif args.placement or args.isolate_worker:
        block = ["shared", "separate", "separate", "shared"]
        trials = [(name, True) for name in block + block]
        if args.pause_control:
            trials.append(("pause", True))
    for index, (mode, trace) in enumerate(trials, 1):
        row = dict(attempt=index, mode=mode, trace=trace)
        if args.channel_loss:
            row["channel_loss"] = True
        elif args.channel_mix or args.channel_load:
            row["channel"], row["sustained"] = channels[index - 1]
        if args.latency_sweep:
            row["capture_frames"], row["worker_nice"] = settings[index - 1]
        elif args.isolate_worker:
            row["worker_nice"] = 19
        elif args.worker_nice:
            row["worker_nice"] = (0, 19, 19, 0, 19, 0, 0, 19)[index - 1]
        try:
            measure(args.binary.resolve(strict=True), row, mix_check=args.mix_check)
        except (OSError, ValueError, RuntimeError, sp.SubprocessError, TypeError,
                KeyError, AttributeError) as error:
            failed = True
            row["error"] = type(error).__name__
        if args.channel_loss or args.channel_mix or args.channel_load:
            if args.channel_loss and row.get("capture_window"):
                detail = row["capture_window"]["links"]
                row["both_rise"] = detail["both_rise"]
                row["rise_wait_ns"] = [detail[k]["rise_peak_wait_ns"] for k in ("system", "microphone")]
            if (args.channel_load or args.channel_loss) and row.get("capture_window"):
                window = row["capture_window"]
                row["capture_xruns"] = [window[name]["xruns"] for name in ("system", "microphone")]
            for key in ("deadlines", "origin", "links", "lookahead", "capture_window", "wait_edges"):
                row.pop(key, None)
            if row.get("xruns"):
                if args.channel_loss and "worker_nice" in row:
                    row["packet_ranges"] = [[track["min_frames"], track["max_frames"]]
                                            for track in row["xruns"]["cadence"].values()]
                for key in ("gaps", "cadence"):
                    row["xruns"].pop(key, None)
        level = "error" if "error" in row else "notice"
        print(f"::{level}::PAIR {json.dumps(row, separators=(',', ':'))}", flush=True)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
