"""Time Lite's first frame and a confirmed response on a visible window."""
import argparse
import hashlib
import json
from pathlib import Path
import platform
import queue
import re
from statistics import median
import subprocess
import sys
import threading
import time


STAGES = ("setup", "native_entry", "event_loop", "window_graphics", "style",
          "before_ui", "first_ui", "after_ui")


def intervals(marker, first_ns):
    fields = marker.split(b" ")
    if (fields[0] != b"RUSTSTUDIO_STAGES" or len(fields) != len(STAGES) + 1
            or not all(re.fullmatch(rb"[0-9]{1,11}", value) for value in fields[1:])):
        raise RuntimeError("expected complete startup stages")
    points = [0, *map(int, fields[1:]), first_ns]
    if points != sorted(points):
        raise RuntimeError("inconsistent startup timestamps")
    # Two processes use independent monotonic clocks. Only compare durations.
    # The residual includes process launch and receipt of the first marker.
    return dict(zip((*STAGES, "outside"), (b-a for a, b in zip(points, points[1:])), strict=True))


def window(pid):
    if sys.platform == "linux":
        from linux_idle_pair import mapped_window
        return (900, 600) if mapped_window(pid, "lite") else None
    from native_idle import platform_counters
    counters, _ = platform_counters()
    return counters.window(pid)


def markers(stream, events):
    for line in stream:
        if line.startswith(b"RUSTSTUDIO_"):
            events.put((time.perf_counter_ns(), line.rstrip(b"\r\n")))
    events.put(None)


def observe(pid, start, events, click=None, *, configured=False, stages=False):
    def receive():
        left = 30 - (time.perf_counter_ns() - start) / 1e9
        if left <= 0:
            raise RuntimeError("startup exceeded 30 seconds")
        try:
            result = events.get(timeout=left)
        except queue.Empty as error:
            raise RuntimeError("missing startup response") from error
        if result is None:
            raise RuntimeError("Lite exited before the startup check completed")
        return result

    if configured and receive()[1] != b"RUSTSTUDIO_PRESET_LOADED":
        raise RuntimeError("Lite did not load saved settings")
    first, marker = receive()
    if marker != b"RUSTSTUDIO_FIRST_FRAME":
        raise RuntimeError("expected a first frame before interaction")
    spans = intervals(receive()[1], first-start) if stages else None
    if click is not None:
        _, marker = receive()
        target = re.fullmatch(rb"RUSTSTUDIO_MUTE_TARGET ([0-9]{1,5}) ([0-9]{1,5})", marker)
        if not target:
            raise RuntimeError("expected mute checkbox coordinates")
        click(pid, *map(int, target.groups()))
    ready, marker = receive()
    if marker != b"RUSTSTUDIO_INTERACTIVE" or not start < first <= ready:
        raise RuntimeError("missing confirmed interaction")
    size = window(pid)
    if not size or min(size) < 400:
        raise RuntimeError("no visible Lite window")
    row = dict(first_frame_ns=first-start, interactive_ns=ready-start, window=list(size))
    if spans is not None:
        row["stages_ns"] = spans
    return row


def launch(binary, click=None, *, configured=False, stages=False):
    mode = "--benchmark-pointer" if click is not None else "--benchmark-interaction"
    command = [binary, mode]
    if stages:
        command.append("--benchmark-stages")
    if configured:
        command.append("--require-preset")
    events = queue.Queue()
    start = time.perf_counter_ns()
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as child:
        reader = threading.Thread(target=markers, args=(child.stdout, events), daemon=True)
        reader.start()
        try:
            report = observe(child.pid, start, events, click, configured=configured, stages=stages)
            if child.poll() is not None:
                raise RuntimeError("Lite exited before verification")
            return report
        finally:
            if child.poll() is None:
                child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
                raise
            reader.join(timeout=2)


def summarize(trials):
    if not trials:
        raise ValueError("no launches")
    for row in trials:
        if (type(row.get("first_frame_ns")) is not int or type(row.get("interactive_ns")) is not int
                or not 0 < row["first_frame_ns"] <= row["interactive_ns"] <= 30_000_000_000):
            raise ValueError("invalid startup interval")
        if "stages_ns" in row or "stages_ns" in trials[0]:
            spans = row.get("stages_ns")
            if ("stages_ns" not in trials[0] or type(spans) is not dict
                    or set(spans) != {*STAGES, "outside"}
                    or any(type(v) is not int or v < 0 for v in spans.values())
                    or sum(spans.values()) != row["first_frame_ns"]):
                raise ValueError("inconsistent startup stages")
        size = row.get("window")
        if (type(size) is not list or len(size) != 2 or any(type(d) is not int or d < 400 for d in size)
                or size != trials[0]["window"]):
            raise ValueError("inconsistent visible window")
    return {key: dict(median_ns=median(row[key] for row in trials), slowest_ns=max(row[key] for row in trials))
            for key in ("first_frame_ns", "interactive_ns")}


def measure(binary, starts=5, click=None, *, configured=False, stages=False):
    binary = Path(binary).resolve(strict=True)
    before = binary.stat()
    if not 1 <= starts <= 100:
        raise ValueError("expected 1 to 100 launches")
    trials = [launch(binary, click, configured=configured, stages=stages) for _ in range(starts)]
    # Hash only after timing, so the check does not populate the executable's
    # page cache before the first invocation.
    with binary.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    after = binary.stat()
    if any(getattr(before, attr) != getattr(after, attr)
           for attr in ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")):
        raise RuntimeError("binary changed during startup trials")
    return dict(system=platform.system(), release=platform.release(), machine=platform.machine(),
                binary_sha256=digest, binary_bytes=after.st_size, mode="pointer" if click else "egui",
                cache="uncontrolled", trials=trials, summary=summarize(trials),
                **({"preset_loaded": True} if configured else {}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--starts", type=int, default=5)
    parser.add_argument("--require-preset", action="store_true")
    parser.add_argument("--stages", action="store_true")
    args = parser.parse_args()
    try:
        print(json.dumps(measure(args.binary, args.starts, configured=args.require_preset, stages=args.stages), indent=2))
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as error:
        parser.error(str(error))
