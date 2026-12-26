"""Measure a visible, already idle Lite or OBS process on Windows or macOS."""
import argparse
import json
import os
import sys
import time


def platform_counters():
    if sys.platform == "darwin":
        import macos_idle
        return macos_idle, "physical_footprint"
    if sys.platform == "win32":
        import windows_idle
        return windows_idle, "private_working_set"
    raise RuntimeError("use linux_idle.py on Linux")


def totals(before, after):
    if not before or before.keys() != after.keys():
        raise RuntimeError("process tree changed during measurement")
    delta = memory = 0
    for pid, (started, cpu, private) in after.items():
        previous, baseline, _ = before[pid]
        if previous != started or cpu < baseline or private <= 0:
            raise RuntimeError("process identity or counters changed")
        delta += cpu - baseline
        memory += private
    return delta, memory


def statistics(cpu_ns, elapsed_ns, cpus, samples):
    if (not samples or min(samples) <= 0 or cpus <= 0 or elapsed_ns <= 0 or cpu_ns < 0):
        raise ValueError("invalid idle measurement")
    return dict(cpu_host_percent=round(100 * cpu_ns / (cpus * elapsed_ns), 6),
                memory_p95_bytes=sorted(samples)[(95 * len(samples) - 1) // 100],
                memory_peak_bytes=max(samples))


def snapshot_groups(counters, roots):
    groups = {}
    seen = set()
    for pid in roots:
        readings = counters.snapshot(pid)
        if pid not in readings or seen.intersection(readings):
            raise RuntimeError("missing or overlapping process trees")
        seen.update(readings)
        groups[pid] = readings
    return groups


def measure_groups(roots, warmup, seconds, *, visible=None):
    """Give services and the visible application one sampling clock."""
    counters, metric = platform_counters()
    cpus = os.cpu_count()
    if (not roots or min(roots) <= 0 or len(set(roots)) != len(roots)
            or warmup < 0 or seconds < 1 or not cpus
            or visible is not None and visible not in roots):
        raise ValueError("invalid target, duration or CPU count")
    if visible is not None:
        size = counters.window(visible)
        if not size or min(size) < 400:
            raise RuntimeError("no visible application window")
    initial = snapshot_groups(counters, roots)
    launched = {pid: initial[pid][pid][0] for pid in roots}
    time.sleep(warmup)
    if visible is not None and counters.window(visible) != size:
        raise RuntimeError("target window changed during warmup")
    previous = snapshot_groups(counters, roots)
    start = time.monotonic_ns()
    if any(previous[pid][pid][0] != launched[pid] for pid in roots):
        raise RuntimeError("target changed during warmup")
    memory = {pid: [] for pid in roots}
    cpu = dict.fromkeys(roots, 0)
    for tick in range(1, seconds + 1):
        remaining = start + tick * 1_000_000_000 - time.monotonic_ns()
        if remaining <= 0:
            raise RuntimeError("missed idle sampling deadline")
        time.sleep(remaining / 1_000_000_000)
        current = snapshot_groups(counters, roots)
        elapsed_ns = time.monotonic_ns() - start
        if elapsed_ns >= (tick + 1) * 1_000_000_000:
            raise RuntimeError("missed idle sampling deadline")
        if visible is not None and counters.window(visible) != size:
            raise RuntimeError("target window lost or resized")
        for pid in roots:
            delta, total = totals(previous[pid], current[pid])
            cpu[pid] += delta
            memory[pid].append(total)
        previous = current
    results = {}
    for pid in roots:
        results[pid] = dict(metric=metric, logical_cpus=cpus, processes=len(previous[pid]),
                            warmup_s=warmup, elapsed_ns=elapsed_ns, cpu_ns=cpu[pid],
                            samples_bytes=memory[pid], **statistics(cpu[pid], elapsed_ns, cpus, memory[pid]))
    if visible is not None:
        results[visible]["window"] = list(size)
    return results, launched


def measure(pid, warmup=60, seconds=300):
    results, _ = measure_groups([pid], warmup, seconds, visible=pid)
    return results[pid]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pid", type=int)
    parser.add_argument("--warmup", type=int, default=60)
    parser.add_argument("--seconds", type=int, default=300)
    args = parser.parse_args()
    print(json.dumps(measure(args.pid, args.warmup, args.seconds)))
