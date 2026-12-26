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


def measure(pid, warmup=60, seconds=300):
    counters, metric = platform_counters()
    cpus = os.cpu_count()
    if pid <= 0 or warmup < 0 or seconds < 1 or not cpus:
        raise ValueError("invalid target, duration or CPU count")
    size = counters.window(pid)
    if not size or min(size) < 400:
        raise RuntimeError("no visible application window")
    launched = counters.snapshot(pid)[pid][0]
    time.sleep(warmup)
    baseline = counters.snapshot(pid)
    if baseline[pid][0] != launched or counters.window(pid) != size:
        raise RuntimeError("target changed during warmup")
    start = time.monotonic_ns()
    memory = []
    cpu_ns = 0
    previous = baseline
    for tick in range(1, seconds + 1):
        remaining = start + tick * 1_000_000_000 - time.monotonic_ns()
        if remaining <= 0:
            raise RuntimeError("missed idle sampling deadline")
        time.sleep(remaining / 1_000_000_000)
        current = counters.snapshot(pid)
        elapsed_ns = time.monotonic_ns() - start
        if elapsed_ns >= (tick + 1) * 1_000_000_000:
            raise RuntimeError("missed idle sampling deadline")
        if counters.window(pid) != size:
            raise RuntimeError("target window lost or resized")
        delta, total = totals(previous, current)
        cpu_ns += delta
        memory.append(total)
        previous = current
    return dict(metric=metric, logical_cpus=cpus, window=list(size), processes=len(baseline),
                warmup_s=warmup, elapsed_ns=elapsed_ns, cpu_ns=cpu_ns, samples_bytes=memory,
                **statistics(cpu_ns, elapsed_ns, cpus, memory))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pid", type=int)
    parser.add_argument("--warmup", type=int, default=60)
    parser.add_argument("--seconds", type=int, default=300)
    args = parser.parse_args()
    print(json.dumps(measure(args.pid, args.warmup, args.seconds)))
