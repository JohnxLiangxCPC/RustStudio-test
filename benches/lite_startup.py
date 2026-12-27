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


def observe(pid, start, events, click=None):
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

    first, marker = receive()
    if marker != b"RUSTSTUDIO_FIRST_FRAME":
        raise RuntimeError("expected a first frame before interaction")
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
    return dict(first_frame_ns=first-start, interactive_ns=ready-start, window=list(size))


def launch(binary, click=None):
    mode = "--benchmark-pointer" if click is not None else "--benchmark-interaction"
    events = queue.Queue()
    start = time.perf_counter_ns()
    with subprocess.Popen([binary, mode], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as child:
        reader = threading.Thread(target=markers, args=(child.stdout, events), daemon=True)
        reader.start()
        try:
            report = observe(child.pid, start, events, click)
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
        size = row.get("window")
        if (type(size) is not list or len(size) != 2 or any(type(d) is not int or d < 400 for d in size)
                or size != trials[0]["window"]):
            raise ValueError("inconsistent visible window")
    return {key: dict(median_ns=median(row[key] for row in trials), slowest_ns=max(row[key] for row in trials))
            for key in ("first_frame_ns", "interactive_ns")}


def measure(binary, starts=5, click=None):
    binary = Path(binary).resolve(strict=True)
    before = binary.stat()
    if not 1 <= starts <= 100:
        raise ValueError("expected 1 to 100 launches")
    trials = [launch(binary, click) for _ in range(starts)]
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
                cache="uncontrolled", trials=trials, summary=summarize(trials))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--starts", type=int, default=5)
    args = parser.parse_args()
    try:
        print(json.dumps(measure(args.binary, args.starts), indent=2))
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as error:
        parser.error(str(error))
