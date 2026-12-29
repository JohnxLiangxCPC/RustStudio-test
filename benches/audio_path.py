"""Compare two release audio_path examples or studio_recorder tests on a POSIX host."""

import argparse
import filecmp
import json
import os
from pathlib import Path
import re
import statistics
import subprocess


MODES = ("aligned", "drift", "loss")
ACTIVITY = ("stereo", "left", "right", "silent")


def cpu_ms():
    import resource

    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return (usage.ru_utime + usage.ru_stime) * 1000


def run(binary, mode, verify):
    if mode in ACTIVITY:
        env = dict(os.environ, RUSTSTUDIO_ACTIVITY_CASE=mode)
        env.pop("RUSTSTUDIO_ACTIVITY_VERIFY", None)
        if verify:
            env["RUSTSTUDIO_ACTIVITY_VERIFY"] = "1"
        args = [binary, "--exact", "audio_probe::activity_cost::measure",
                "--ignored", "--nocapture", "--test-threads=1"]
        start = cpu_ms()
        text = subprocess.check_output(args, text=True, timeout=60, env=env)
        cost = cpu_ms() - start
        # libtest also exits successfully when the test name did not match.
        rows = re.findall(rf"\bactivity {mode} 6000 blocks checksum (\d+)$", text, re.M)
        if len(rows) != 1 or bool(int(rows[0])) != verify or cost <= 0:
            raise ValueError(f"invalid {mode} activity result from {binary}")
        return cost, int(rows[0])
    args = [binary, mode]
    if verify:
        args.append("--verify")
    start = cpu_ms()
    text = subprocess.check_output(args, text=True, timeout=60).strip()
    cost = cpu_ms() - start
    match = re.fullmatch(
        rf"{mode} 6000 blocks Summary \{{ missing: \[(\d+), (\d+)\], shared: (\d+), checksum: (\d+) \}}",
        text,
    )
    if not match or cost <= 0:
        raise ValueError(f"invalid {mode} result from {binary}")
    system, mic, shared, checksum = map(int, match.groups())
    expected = (95232, 142848, 95232) if mode == "loss" else (0, 0, 0)
    if (system, mic, shared) != expected or bool(checksum) != verify:
        raise ValueError(f"unexpected missing counts or checksum for {mode}")
    return cost, checksum


def compare(before, after, mode, pairs):
    # Warm both binaries and compare every output via the untimed checksum.
    if pairs < 2 or pairs % 2:
        raise ValueError("expected an even number of pairs")
    _, control = run(before, mode, True)
    _, current = run(after, mode, True)
    if current != control:
        raise ValueError(f"changed {mode} PCM checksum")
    results = [[], []]
    for pair in range(pairs):
        order = (0, 1) if pair % 2 == 0 else (1, 0)
        for index in order:
            elapsed, _ = run((before, after)[index], mode, False)
            results[index].append(round(elapsed, 6))
    left, right = map(statistics.median, results)
    delta = statistics.median(b - a for a, b in zip(*results))
    return dict(blocks=6000, checksum=str(control), before_ms=results[0], after_ms=results[1],
                median_before_ms=left, median_after_ms=right,
                paired_delta_ns_per_block=round(delta * 1_000_000 / 6000, 2),
                change_percent=round(100 * (right / left - 1), 2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    parser.add_argument("--pairs", type=int, default=10)
    parser.add_argument("--activity", action="store_true",
                        help="exercise the recorder mix using two studio_recorder test binaries")
    args = parser.parse_args()
    if filecmp.cmp(args.before, args.after, shallow=False):
        parser.error("supply two distinct release builds")
    print(json.dumps({mode: compare(args.before.resolve(), args.after.resolve(), mode, args.pairs)
                      for mode in (ACTIVITY if args.activity else MODES)}, indent=2))


if __name__ == "__main__":
    main()
